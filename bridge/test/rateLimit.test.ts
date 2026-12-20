import { describe, expect, test } from 'bun:test';
import { RateLimitQueueFullError, TokenBucket, UPSTREAM_UNAVAILABLE_RETRY_AFTER_S, createHttpRateLimiter, createRateLimiter, extractRetryAfter, noteRetryAfterIfPresent, upstreamUnavailableRetryAfter } from '../src/rateLimit';

describe('TokenBucket', () => {
    test('rate <= 0 disables the bucket', () => {
        const b = new TokenBucket(0);
        expect(b.isEnabled()).toBe(false);
        const b2 = new TokenBucket(-5);
        expect(b2.isEnabled()).toBe(false);
    });

    test('positive rate enables the bucket with a default burst', () => {
        const b = new TokenBucket(5);
        expect(b.isEnabled()).toBe(true);
        expect(b.capacity).toBe(Math.max(1, Math.ceil(5 * 2)));
    });

    test('an explicit burst overrides the default capacity', () => {
        const b = new TokenBucket(5, 2);
        expect(b.isEnabled()).toBe(true);
        expect(b.capacity).toBe(2);
    });

    test('acquire returns immediately while tokens remain', async () => {
        const b = new TokenBucket(100, 10);
        for (let i = 0; i < 5; i++) {
            await b.acquire();
        }
    });

    test('acquire waits for refill once tokens are exhausted', async () => {
        const b = new TokenBucket(20, 1); // 1 token, refills 1 per 50ms
        const t0 = Date.now();
        await b.acquire();
        await b.acquire();
        await b.acquire();
        const elapsed = Date.now() - t0;
        // two refills after the initial token => ~100ms of waiting
        expect(elapsed).toBeGreaterThanOrEqual(80);
    });

    test('noteRetryAfter pushes resumeAt into the future', async () => {
        const b = new TokenBucket(10, 1);
        b.noteRetryAfter(2);
        const t0 = Date.now();
        await b.acquire();
        const elapsed = Date.now() - t0;
        expect(elapsed).toBeGreaterThanOrEqual(1500);
    });

    test('noteRetryAfter ignores a zero/short retry when the min interval dominates', () => {
        const b = new TokenBucket(10, 1); // min backoff = 100ms
        b.noteRetryAfter(0);
        b.noteRetryAfter(0.05);
    });

    test('acquire resolves waiters in FIFO order under contention', async () => {
        const b = new TokenBucket(20, 1); // 1 token, refills 1 per 50ms
        await b.acquire(); // drain the initial token
        const order: number[] = [];
        const promises = [0, 1, 2, 3, 4].map((i) =>
            b.acquire().then(() => {
                order.push(i);
            }),
        );
        await Promise.all(promises);
        expect(order).toEqual([0, 1, 2, 3, 4]);
    });

    test('noteRetryAfter pauses the whole queue, not just the head', async () => {
        const b = new TokenBucket(20, 1); // 1 token, refills 1 per 50ms
        await b.acquire(); // drain the initial token
        b.noteRetryAfter(0.5); // 500ms backoff, min backoff = 50ms
        const t0 = Date.now();
        const order: number[] = [];
        const promises = [0, 1, 2].map((i) =>
            b.acquire().then(() => {
                order.push(i);
            }),
        );
        await Promise.all(promises);
        const elapsed = Date.now() - t0;
        // All three waiters must wait out the retry-after, then drain in order.
        expect(elapsed).toBeGreaterThanOrEqual(400);
        expect(order).toEqual([0, 1, 2]);
    });

    test('acquire rejects with RateLimitQueueFullError when the queue is full', async () => {
        const b = new TokenBucket(200, 1); // 1 token, refills 1 per 5ms
        await b.acquire(); // drain the initial token
        const parked: Promise<void>[] = [];
        for (let i = 0; i < TokenBucket.MAX_PARKED_WAITERS; i++) {
            parked.push(b.acquire());
        }
        await expect(b.acquire()).rejects.toThrow(RateLimitQueueFullError);
        // The parked waiters still drain in order once tokens refill.
        const order: number[] = [];
        parked.forEach((p, i) => p.then(() => order.push(i)));
        await Promise.all(parked);
        expect(order).toEqual(Array.from({ length: TokenBucket.MAX_PARKED_WAITERS }, (_, i) => i));
    });
});

describe('createRateLimiter', () => {
    test('defaults to disabled', () => {
        const prev = process.env.PROTON_BRIDGE_RATE_LIMIT;
        delete process.env.PROTON_BRIDGE_RATE_LIMIT;
        try {
            expect(createRateLimiter().isEnabled()).toBe(false);
        } finally {
            if (prev !== undefined) process.env.PROTON_BRIDGE_RATE_LIMIT = prev;
        }
    });

    test('enables from env', () => {
        const prev = process.env.PROTON_BRIDGE_RATE_LIMIT;
        process.env.PROTON_BRIDGE_RATE_LIMIT = '3';
        try {
            expect(createRateLimiter().isEnabled()).toBe(true);
        } finally {
            if (prev !== undefined) process.env.PROTON_BRIDGE_RATE_LIMIT = prev;
        }
    });

    test('uses the configured burst as capacity', () => {
        const prevRate = process.env.PROTON_BRIDGE_RATE_LIMIT;
        const prevBurst = process.env.PROTON_BRIDGE_RATE_BURST;
        process.env.PROTON_BRIDGE_RATE_LIMIT = '3';
        process.env.PROTON_BRIDGE_RATE_BURST = '2';
        try {
            const limiter = createRateLimiter();
            expect(limiter.isEnabled()).toBe(true);
            expect(limiter.capacity).toBe(2);
        } finally {
            if (prevRate !== undefined) process.env.PROTON_BRIDGE_RATE_LIMIT = prevRate;
            else delete process.env.PROTON_BRIDGE_RATE_LIMIT;
            if (prevBurst !== undefined) process.env.PROTON_BRIDGE_RATE_BURST = prevBurst;
            else delete process.env.PROTON_BRIDGE_RATE_BURST;
        }
    });

    test('startup log prints the configured burst, not the default', () => {
        const prevRate = process.env.PROTON_BRIDGE_RATE_LIMIT;
        const prevBurst = process.env.PROTON_BRIDGE_RATE_BURST;
        const prevLog = console.log;
        process.env.PROTON_BRIDGE_RATE_LIMIT = '3';
        process.env.PROTON_BRIDGE_RATE_BURST = '2';
        const messages: string[] = [];
        console.log = (msg: unknown) => {
            messages.push(String(msg));
        };
        try {
            createRateLimiter();
            const log = messages.find((m) => m.includes('rate limit enabled'));
            expect(log).toBeDefined();
            expect(log).toContain('burst 2');
            expect(log).not.toContain('burst 6');
        } finally {
            console.log = prevLog;
            if (prevRate !== undefined) process.env.PROTON_BRIDGE_RATE_LIMIT = prevRate;
            else delete process.env.PROTON_BRIDGE_RATE_LIMIT;
            if (prevBurst !== undefined) process.env.PROTON_BRIDGE_RATE_BURST = prevBurst;
            else delete process.env.PROTON_BRIDGE_RATE_BURST;
        }
    });
});

describe('createHttpRateLimiter', () => {
    const HTTP_VAR = 'PROTON_BRIDGE_RATE_LIMIT_HTTP';
    const OPS_VAR = 'PROTON_BRIDGE_RATE_LIMIT';

    async function withEnv(changes: Record<string, string | undefined>, fn: () => void | Promise<void>): Promise<void> {
        const prev: Record<string, string | undefined> = {};
        for (const [k, v] of Object.entries(changes)) {
            prev[k] = process.env[k];
            if (v === undefined) {
                delete process.env[k];
            } else {
                process.env[k] = v;
            }
        }
        try {
            await fn();
        } finally {
            for (const [k, v] of Object.entries(changes)) {
                if (v === undefined) continue;
                if (prev[k] === undefined) {
                    delete process.env[k];
                } else {
                    process.env[k] = prev[k]!;
                }
            }
        }
    }

    test('disabled when the operation layer is disabled (default)', async () => {
        await withEnv({ [HTTP_VAR]: undefined, [OPS_VAR]: undefined }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(false);
        });
    });

    test('derives the HTTP rate as ops x10', async () => {
        await withEnv({ [HTTP_VAR]: undefined, [OPS_VAR]: '3' }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(true);
        });
    });

    test('an explicit value wins over the derived default', async () => {
        await withEnv({ [HTTP_VAR]: '12', [OPS_VAR]: '3' }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(true);
        });
    });

    test('an empty string is treated as unset (derives from the ops rate)', async () => {
        await withEnv({ [HTTP_VAR]: '', [OPS_VAR]: '3' }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(true);
        });
    });

    test('explicit "0" disables the HTTP layer even when ops is enabled', async () => {
        await withEnv({ [HTTP_VAR]: '0', [OPS_VAR]: '3' }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(false);
        });
    });

    test('a non-numeric explicit value disables the HTTP layer', async () => {
        await withEnv({ [HTTP_VAR]: 'lots', [OPS_VAR]: '3' }, () => {
            expect(createHttpRateLimiter().isEnabled()).toBe(false);
        });
    });

    test('an enabled HTTP bucket paces acquires after a Retry-After backoff', async () => {
        await withEnv({ [HTTP_VAR]: '1000', [OPS_VAR]: undefined }, () => {
            const limiter = createHttpRateLimiter();
            expect(limiter.isEnabled()).toBe(true);
            limiter.noteRetryAfter(0.25);
            const t0 = Date.now();
            return limiter.acquire().then(() => {
                expect(Date.now() - t0).toBeGreaterThanOrEqual(200);
            });
        });
    });
});

function makeResponse(status: number, retryAfter?: string): Response {
    const headers = new Headers();
    if (retryAfter !== undefined) headers.set('retry-after', retryAfter);
    return new Response(null, { status, headers });
}

describe('extractRetryAfter', () => {
    test('returns null for non-objects', () => {
        expect(extractRetryAfter(null)).toBeNull();
        expect(extractRetryAfter(undefined)).toBeNull();
        expect(extractRetryAfter('string')).toBeNull();
    });

    test('returns null when there is no response', () => {
        expect(extractRetryAfter({ status: 429 })).toBeNull();
    });

    test('ignores non-429/503 statuses', () => {
        expect(extractRetryAfter({ response: makeResponse(500) })).toBeNull();
        expect(extractRetryAfter({ response: makeResponse(200) })).toBeNull();
    });

    test('extracts a numeric retry-after', () => {
        expect(extractRetryAfter({ response: makeResponse(429, '5') })).toBe(5);
        expect(extractRetryAfter({ response: makeResponse(503, '12') })).toBe(12);
    });

    test('defaults to 1 when the header is missing', () => {
        expect(extractRetryAfter({ response: makeResponse(429) })).toBe(1);
    });

    test('defaults to 1 for an unparseable header', () => {
        expect(extractRetryAfter({ response: makeResponse(429, 'not-a-date') })).toBe(1);
    });

    test('parses an HTTP-date retry-after in the future', () => {
        const future = new Date(Date.now() + 30_000).toUTCString();
        const got = extractRetryAfter({ response: makeResponse(429, future) });
        expect(got).not.toBeNull();
        expect(got!).toBeGreaterThan(20);
    });

    test('falls back to cause.response', () => {
        expect(extractRetryAfter({ cause: { response: makeResponse(429, '7') } })).toBe(7);
    });
});

describe('noteRetryAfterIfPresent', () => {
    test('a 429 with Retry-After advances the bucket', async () => {
        const b = new TokenBucket(10, 1);
        noteRetryAfterIfPresent(b, { response: makeResponse(429, '2') });
        const t0 = Date.now();
        await b.acquire();
        expect(Date.now() - t0).toBeGreaterThanOrEqual(1500);
    });

    test('a 503 with Retry-After advances the bucket', async () => {
        const b = new TokenBucket(10, 1);
        noteRetryAfterIfPresent(b, { response: makeResponse(503, '2') });
        const t0 = Date.now();
        await b.acquire();
        expect(Date.now() - t0).toBeGreaterThanOrEqual(1500);
    });

    test('a non-retry error leaves the bucket untouched', async () => {
        const b = new TokenBucket(10, 1);
        noteRetryAfterIfPresent(b, { response: makeResponse(500) });
        noteRetryAfterIfPresent(b, new Error('boom'));
        const t0 = Date.now();
        await b.acquire();
        expect(Date.now() - t0).toBeLessThan(100);
    });

    test('null/undefined errors are no-ops', async () => {
        const b = new TokenBucket(10, 1);
        noteRetryAfterIfPresent(b, null);
        noteRetryAfterIfPresent(b, undefined);
        const t0 = Date.now();
        await b.acquire();
        expect(Date.now() - t0).toBeLessThan(100);
    });
});

describe('TokenBucket fairness and close', () => {
    test('a newcomer never jumps parked waiters', async () => {
        const b = new TokenBucket(20, 1); // 1 token, refills 1 per 50ms
        await b.acquire(); // drain
        const order: string[] = [];
        const first = b.acquire().then(() => order.push('parked'));
        // Let a token refill while `first` is parked, then race a newcomer.
        await new Promise((r) => setTimeout(r, 70));
        const second = b.acquire().then(() => order.push('newcomer'));
        await Promise.all([first, second]);
        expect(order).toEqual(['parked', 'newcomer']);
    });

    test('close rejects parked waiters and refuses new acquires', async () => {
        const b = new TokenBucket(1, 1);
        await b.acquire();
        const parked = b.acquire();
        b.close('shutting down');
        await expect(parked).rejects.toThrow('shutting down');
        await expect(b.acquire()).rejects.toThrow('rate limiter closed');
    });
});

describe('upstreamUnavailableRetryAfter', () => {
    const named = (name: string, extra: Record<string, unknown> = {}) => Object.assign(new Error('x'), { name, ...extra });

    test('Proton outages map to a retry delay', () => {
        expect(upstreamUnavailableRetryAfter(named('ServerError'))).toBe(UPSTREAM_UNAVAILABLE_RETRY_AFTER_S);
        expect(upstreamUnavailableRetryAfter(named('RateLimitedError'))).toBe(UPSTREAM_UNAVAILABLE_RETRY_AFTER_S);
        expect(upstreamUnavailableRetryAfter(named('ConnectionError'))).toBe(UPSTREAM_UNAVAILABLE_RETRY_AFTER_S);
        expect(upstreamUnavailableRetryAfter(named('APIHTTPError', { statusCode: 503 }))).toBe(UPSTREAM_UNAVAILABLE_RETRY_AFTER_S);
    });

    test('client-side and API-code errors are not outages', () => {
        expect(upstreamUnavailableRetryAfter(named('APIHTTPError', { statusCode: 404 }))).toBeNull();
        expect(upstreamUnavailableRetryAfter(named('APICodeError', { code: 2501 }))).toBeNull();
        expect(upstreamUnavailableRetryAfter(named('ValidationError'))).toBeNull();
        expect(upstreamUnavailableRetryAfter(new Error('boom'))).toBeNull();
        expect(upstreamUnavailableRetryAfter(null)).toBeNull();
        expect(upstreamUnavailableRetryAfter('string')).toBeNull();
    });

    test('follows the cause chain', () => {
        const wrapped = Object.assign(new Error('wrap'), { cause: named('ServerError') });
        expect(upstreamUnavailableRetryAfter(wrapped)).toBe(UPSTREAM_UNAVAILABLE_RETRY_AFTER_S);
    });
});
