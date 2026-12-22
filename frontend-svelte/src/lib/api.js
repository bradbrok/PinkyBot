const API = window.location.origin;

function authRedirectTarget(payload) {
    const next = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    const path = payload && payload.setup_required ? '/setup' : '/login';
    return `${path}?next=${encodeURIComponent(next || '/')}`;
}

export async function api(method, path, body, { keepalive = false } = {}) {
    const opts = {
        method,
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        keepalive,
    };
    if (body) opts.body = JSON.stringify(body);
    const resp = await fetch(`${API}${path}`, opts);
    if (!resp.ok) {
        const contentType = resp.headers.get('content-type') || '';
        const raw = await resp.text();
        let payload = null;
        if (contentType.includes('application/json')) {
            try {
                payload = JSON.parse(raw);
            } catch {
                payload = null;
            }
        }
        if (
            resp.status === 401 &&
            payload &&
            typeof payload.setup_required === 'boolean' &&
            !['/login', '/setup', '/landing'].includes(window.location.pathname)
        ) {
            window.location.href = authRedirectTarget(payload);
        }
        let detail = payload ? (payload.detail || JSON.stringify(payload)) : raw;
        if (detail && typeof detail === 'object') {
            detail = typeof detail.message === 'string' ? detail.message : JSON.stringify(detail);
        }
        const error = new Error(`${resp.status}: ${detail}`);
        error.status = resp.status;
        throw error;
    }
    return resp.json();
}

export function sse(path) {
    return new EventSource(`${API}${path}`);
}
