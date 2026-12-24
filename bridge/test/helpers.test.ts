import { describe, expect, test } from 'bun:test';
import { BRIDGE_APP_VERSION, CACHE_FILE_GLOB, classifyMediaType, clearCacheFiles, exceedsVideoTempCap, headResponseHeaders, isValidEventId, isValidUid, MAX_UID_BATCH, nodeToJson, parseJsonBody, parseRange, sanitizedErrorBody, STALE_WORK_FILE_GLOB, summarizeEvents, sweepStaleWorkFiles, tagNames, type PhotoNodeLike, withTimeoutSignal } from '../src/helpers';

function makeNode(overrides: Partial<PhotoNodeLike> = {}): PhotoNodeLike {
    return {
        uid: 'n1',
        name: { value: 'photo.jpg', key: 'photo-key' },
        mediaType: 'image/jpeg',
        photo: {
            captureTime: new Date('2024-01-15T10:30:00Z'),
            albums: [{ nodeUid: 'al1' }, { nodeUid: 'al2' }],
            tags: [0, 3],
            mainPhotoNodeUid: 'n1',
            relatedPhotoNodeUids: ['n2'],
        },
        activeRevision: {
            claimedDigests: { sha1: 'abc123' },
            claimedSize: 2048,
        },
        creationTime: new Date('2024-01-15T10:31:00Z'),
        modificationTime: new Date('2024-01-15T10:32:00Z'),
        ...overrides,
    };
}

describe('classifyMediaType', () => {
    test('null mediaType (metadata lookup failed) is unknown, not image', () => {
        const c = classifyMediaType(null);
        expect(c.kind).toBe('unknown');
        expect(c.contentType).toBe('application/octet-stream');
    });

    test('video media type is video with its own content type', () => {
        const c = classifyMediaType('video/mp4');
        expect(c.kind).toBe('video');
        expect(c.contentType).toBe('video/mp4');
    });

    test('image media type is image with its own content type', () => {
        const c = classifyMediaType('image/jpeg');
        expect(c.kind).toBe('image');
        expect(c.contentType).toBe('image/jpeg');
    });

    test('non-image non-video media type is unknown', () => {
        const c = classifyMediaType('application/pdf');
        expect(c.kind).toBe('unknown');
        expect(c.contentType).toBe('application/octet-stream');
    });
});

describe('nodeToJson', () => {
    test('maps a fully populated node', () => {
        const j = nodeToJson(makeNode());
        expect(j.uid).toBe('n1');
        expect(j.name).toBe('photo.jpg');
        expect(j.mediaType).toBe('image/jpeg');
        expect(j.captureTime).toBe('2024-01-15T10:30:00.000Z');
        expect(j.albums).toEqual(['al1', 'al2']);
        expect(j.sha1).toBe('abc123');
        expect(j.size).toBe(2048);
        expect(j.tags).toEqual(['Favorites', 'LivePhotos']);
        expect(j.mainPhotoNodeUid).toBe('n1');
        expect(j.relatedPhotoNodeUids).toEqual(['n2']);
    });

    test('falls back to name.key when value is missing', () => {
        const j = nodeToJson(makeNode({ name: { key: 'fallback-key' } }));
        expect(j.name).toBe('fallback-key');
    });

    test('handles a node with no photo (captureTime null, empty collections)', () => {
        const j = nodeToJson(makeNode({ photo: undefined, activeRevision: undefined }));
        expect(j.captureTime).toBeNull();
        expect(j.albums).toEqual([]);
        expect(j.sha1).toBeNull();
        expect(j.size).toBeNull();
        expect(j.tags).toEqual([]);
        expect(j.relatedPhotoNodeUids).toEqual([]);
    });

    test('maps unknown tag ids to their string form', () => {
        const j = nodeToJson(makeNode({ photo: { ...makeNode().photo, tags: [99] } }));
        expect(j.tags).toEqual(['99']);
    });

    test('size falls back to storageSize', () => {
        const j = nodeToJson(makeNode({ activeRevision: { storageSize: 512 } }));
        expect(j.size).toBe(512);
    });

    test('nulls capture/creation/modification when absent', () => {
        const j = nodeToJson(makeNode({ photo: { tags: [] }, creationTime: undefined, modificationTime: undefined }));
        expect(j.captureTime).toBeNull();
        expect(j.creationTime).toBeNull();
        expect(j.modificationTime).toBeNull();
    });
});

describe('isValidUid', () => {
    const valid = [
        'abc123',
        'ABC_123-def',
        'a'.repeat(177),
        '0',
        'photo-uid_1',
        'PNR_abc==~def==',
        'uid_with=padding==',
        'a~b',
    ];
    for (const uid of valid) {
        test(`accepts ${JSON.stringify(uid.length > 20 ? uid.slice(0, 20) + '…' : uid)}`, () => {
            expect(isValidUid(uid)).toBe(true);
        });
    }

    const invalid: Array<[unknown, string]> = [
        ['../../etc/passwd', 'path traversal'],
        ['..', 'dotdot'],
        ['a/b', 'forward slash'],
        ['a\\b', 'backslash'],
        ['a b', 'whitespace'],
        ['a\nb', 'newline'],
        ['a\u0000b', 'nul byte'],
        ['', 'empty string'],
        ['a'.repeat(513), 'too long'],
        [42, 'non-string number'],
        [null, 'null'],
        [undefined, 'undefined'],
        [['abc'], 'array'],
        [{ uid: 'abc' }, 'object'],
    ];
    for (const [uid, label] of invalid) {
        test(`rejects ${label}`, () => {
            expect(isValidUid(uid)).toBe(false);
        });
    }
});

describe('MAX_UID_BATCH', () => {
    test('is a positive bounded cap', () => {
        expect(MAX_UID_BATCH).toBeGreaterThan(0);
        expect(MAX_UID_BATCH).toBeLessThanOrEqual(5000);
    });
});

describe('CACHE_FILE_GLOB', () => {
    const cases: Array<[string, boolean]> = [
        ['cache-abc.sqlite', true],
        ['cache-abc.sqlite-shm', true],
        ['cache-abc.sqlite-wal', true],
        ['cache-123.sqlite-shm', true],
        ['CACHE-X.SQLITE', true],
        ['auth-session.json', false],
        ['not-a-cache.txt', false],
        ['cache-abc.db', false],
        ['cache.sqlite', false],
    ];
    for (const [name, expected] of cases) {
        test(`${name} => ${expected}`, () => {
            expect(CACHE_FILE_GLOB.test(name)).toBe(expected);
        });
    }
});

describe('clearCacheFiles', () => {
    test('reports successfully unlinked files as removed', async () => {
        const { removed, failed } = await clearCacheFiles(['cache-a.sqlite', 'cache-b.sqlite'], async () => {});
        expect(removed).toEqual(['cache-a.sqlite', 'cache-b.sqlite']);
        expect(failed).toEqual([]);
    });

    test('treats ENOENT as removed (already gone)', async () => {
        const { removed, failed } = await clearCacheFiles(['cache-a.sqlite'], async () => {
            throw Object.assign(new Error('no such file'), { code: 'ENOENT' });
        });
        expect(removed).toEqual(['cache-a.sqlite']);
        expect(failed).toEqual([]);
    });

    test('collects EACCES into failed', async () => {
        const { removed, failed } = await clearCacheFiles(['cache-a.sqlite'], async () => {
            throw Object.assign(new Error('permission denied'), { code: 'EACCES' });
        });
        expect(removed).toEqual([]);
        expect(failed).toEqual(['cache-a.sqlite']);
    });

    test('collects EIO into failed', async () => {
        const { removed, failed } = await clearCacheFiles(['cache-a.sqlite'], async () => {
            throw Object.assign(new Error('i/o error'), { code: 'EIO' });
        });
        expect(removed).toEqual([]);
        expect(failed).toEqual(['cache-a.sqlite']);
    });

    test('classifies a mixed batch independently', async () => {
        const { removed, failed } = await clearCacheFiles(
            ['cache-ok.sqlite', 'cache-gone.sqlite', 'cache-locked.sqlite'],
            async (name) => {
                if (name === 'cache-ok.sqlite') return;
                if (name === 'cache-gone.sqlite') throw Object.assign(new Error('gone'), { code: 'ENOENT' });
                throw Object.assign(new Error('locked'), { code: 'EBUSY' });
            },
        );
        expect(removed).toEqual(['cache-ok.sqlite', 'cache-gone.sqlite']);
        expect(failed).toEqual(['cache-locked.sqlite']);
    });

    test('returns empty lists for empty input', async () => {
        const { removed, failed } = await clearCacheFiles([], async () => {});
        expect(removed).toEqual([]);
        expect(failed).toEqual([]);
    });
});

describe('STALE_WORK_FILE_GLOB', () => {
    const cases: Array<[string, boolean]> = [
        ['photo_uid-550e8400-e29b-41d4-a716-446655440000.full', true],
        // Real Proton uid shape: `{shareId}==~{linkId}==` (base64 padding + `~`).
        // The glob missed these for months and 1.2 GB of orphans piled up.
        ['PNR_VlVhfS8wTtid1KTK_dj8wXY0USLCUCyp_hi7ZoIa7aZYuJiWP8TVOK1xQDL1O3CB7OVpPOkxyPuXJvfi1w==~05TI0ffNLgfyaRzhb1Wpbl9p-buUH0xhOlP22ksGZzrFzWIv_3WRmzdPN8KQVBJsMT3Yq6W5UgKMF0A8rszltg==-a3a2e066-2d49-4f95-9cd6-4eda949f332d.full', true],
        ['abc123-def456.full', false], // uuid part is not a UUID
        ['a-b.full', false],
        ['0-1.full', false],
        ['abc123.full', false], // missing uuid part
        ['abc123-def456.tmp', false], // wrong extension
        ['abc123-def456.full.bak', false], // extra suffix
        ['../etc.full', false], // path chars
        ['', false],
    ];
    for (const [name, expected] of cases) {
        test(`${name} => ${expected}`, () => {
            expect(STALE_WORK_FILE_GLOB.test(name)).toBe(expected);
        });
    }
});

describe('sweepStaleWorkFiles', () => {
    const now = 1_000_000_000_000;
    const maxAge = 5 * 60 * 1000; // 5 minutes
    const cutoff = now - maxAge; // 999_700_000_000

    test('removes stale work files, keeps fresh ones', () => {
        const entries = [
            { name: 'abc123-550e8400-e29b-41d4-a716-446655440000.full', mtimeMs: cutoff - 1 }, // stale
            { name: 'def456-660e8400-e29b-41d4-a716-446655440000.full', mtimeMs: now }, // fresh
            { name: 'ghi789-770e8400-e29b-41d4-a716-446655440000.full', mtimeMs: cutoff + 1 }, // fresh (just at edge)
        ];
        const removed = sweepStaleWorkFiles(entries, now, maxAge);
        expect(removed).toEqual(['abc123-550e8400-e29b-41d4-a716-446655440000.full']);
    });

    test('ignores non-work files', () => {
        const entries = [
            { name: 'auth-session.json', mtimeMs: 0 },
            { name: 'cache-abc.sqlite', mtimeMs: 0 },
            { name: 'some-other-file.txt', mtimeMs: 0 },
        ];
        const removed = sweepStaleWorkFiles(entries, now, maxAge);
        expect(removed).toEqual([]);
    });

    test('returns empty for empty input', () => {
        expect(sweepStaleWorkFiles([], now, maxAge)).toEqual([]);
    });

    test('removes all stale work files when all are old', () => {
        const entries = [
            { name: 'a-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.full', mtimeMs: 0 },
            { name: 'b-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.full', mtimeMs: 1000 },
            { name: 'c-cccccccc-cccc-cccc-cccc-cccccccccccc.full', mtimeMs: cutoff - 100 },
        ];
        const removed = sweepStaleWorkFiles(entries, now, maxAge);
        expect(removed).toEqual(['a-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.full', 'b-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.full', 'c-cccccccc-cccc-cccc-cccc-cccccccccccc.full']);
    });

    test('exact cutoff boundary: equal to cutoff is NOT removed', () => {
        const entries = [
            { name: 'a-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.full', mtimeMs: cutoff }, // exactly at cutoff — not stale
            { name: 'b-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.full', mtimeMs: cutoff - 1 }, // just below — stale
        ];
        const removed = sweepStaleWorkFiles(entries, now, maxAge);
        expect(removed).toEqual(['b-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.full']);
    });
});

describe('parseRange', () => {
    test('returns null when there is no header', () => {
        expect(parseRange(null, 100)).toBeNull();
        expect(parseRange(undefined, 100)).toBeNull();
        expect(parseRange('', 100)).toBeNull();
    });

    test('returns null for an unsupported form', () => {
        expect(parseRange('bytes=0-1,2-3', 100)).toBeNull();
        expect(parseRange('items=0-1', 100)).toBeNull();
    });

    test('full open range start- serves to end', () => {
        const r = parseRange('bytes=10-', 100)!;
        expect(r.status).toBe(206);
        expect(r.range).toEqual({ start: 10, end: 99, length: 90 });
    });

    test('closed range', () => {
        const r = parseRange('bytes=10-19', 100)!;
        expect(r.status).toBe(206);
        expect(r.range).toEqual({ start: 10, end: 19, length: 10 });
    });

    test('clamps end to size-1', () => {
        const r = parseRange('bytes=50-200', 100)!;
        expect(r.range).toEqual({ start: 50, end: 99, length: 50 });
    });

    test('suffix range -N', () => {
        const r = parseRange('bytes=-20', 100)!;
        expect(r.range).toEqual({ start: 80, end: 99, length: 20 });
    });

    test('suffix larger than size starts at 0', () => {
        const r = parseRange('bytes=-500', 100)!;
        expect(r.range).toEqual({ start: 0, end: 99, length: 100 });
    });

    test('start at or beyond size yields 416 with content-range', () => {
        const r = parseRange('bytes=100-', 100)!;
        expect(r.status).toBe(416);
        expect(r.contentRange).toBe('bytes */100');
        expect(r.range).toBeUndefined();
    });
});

describe('headResponseHeaders', () => {
    test('video with known size: 200 with Content-Length and Accept-Ranges', () => {
        const { status, headers } = headResponseHeaders('vid1', 'video/mp4', 5_000_000_000, null);
        expect(status).toBe(200);
        expect(headers['Content-Length']).toBe('5000000000');
        expect(headers['Accept-Ranges']).toBe('bytes');
        expect(headers['Content-Type']).toBe('video/mp4');
        expect(headers['Cache-Control']).toBe('no-store');
        expect(headers['X-Photo-Uid']).toBe('vid1');
        expect(headers['Content-Range']).toBeUndefined();
    });

    test('video with satisfiable Range: 206 with Content-Range', () => {
        const { status, headers } = headResponseHeaders('vid1', 'video/mp4', 1000, 'bytes=100-199');
        expect(status).toBe(206);
        expect(headers['Content-Length']).toBe('100');
        expect(headers['Content-Range']).toBe('bytes 100-199/1000');
    });

    test('video with unsatisfiable Range: 416 with Content-Range', () => {
        const { status, headers } = headResponseHeaders('vid1', 'video/mp4', 1000, 'bytes=1000-');
        expect(status).toBe(416);
        expect(headers['Content-Range']).toBe('bytes */1000');
        expect(headers['Content-Length']).toBeUndefined();
    });

    test('image (size null): 200 with no Content-Length and no Accept-Ranges', () => {
        const { status, headers } = headResponseHeaders('img1', 'image/jpeg', null, null);
        expect(status).toBe(200);
        expect(headers['Content-Length']).toBeUndefined();
        expect(headers['Accept-Ranges']).toBeUndefined();
        expect(headers['Content-Type']).toBe('image/jpeg');
    });

    test('unknown-size video (size null) still omits Content-Length', () => {
        const { status, headers } = headResponseHeaders('vid1', 'video/mp4', null, null);
        expect(status).toBe(200);
        expect(headers['Content-Length']).toBeUndefined();
    });
});

describe('exceedsVideoTempCap', () => {
    test('cap of 0 disables the guard', () => {
        expect(exceedsVideoTempCap(10_000_000_000, 0)).toBe(false);
    });

    test('size at or under the cap is allowed', () => {
        expect(exceedsVideoTempCap(1_000, 1_000)).toBe(false);
        expect(exceedsVideoTempCap(999, 1_000)).toBe(false);
    });

    test('size over the cap is refused', () => {
        expect(exceedsVideoTempCap(1_001, 1_000)).toBe(true);
    });

    test('unknown size bypasses the guard', () => {
        expect(exceedsVideoTempCap(null, 1_000)).toBe(false);
    });
});

describe('parseJsonBody', () => {
    test('parses a valid JSON body', async () => {
        const req = new Request('http://localhost/nodes', { method: 'POST', body: '{"uids":["a"]}' });
        expect(await parseJsonBody(req)).toEqual({ uids: ['a'] });
    });

    test('returns null for a malformed JSON body', async () => {
        const req = new Request('http://localhost/nodes', { method: 'POST', body: '{' });
        expect(await parseJsonBody(req)).toBeNull();
    });

    test('returns null for an empty body', async () => {
        const req = new Request('http://localhost/nodes', { method: 'POST', body: '' });
        expect(await parseJsonBody(req)).toBeNull();
    });
});

describe('sanitizedErrorBody', () => {
    test('returns ok:false with a generic message', () => {
        const body = sanitizedErrorBody('abc12345');
        expect(body.ok).toBe(false);
        expect(body.error).toBe('internal error');
    });

    test('never includes the underlying error text', () => {
        const body = sanitizedErrorBody('abc12345');
        const serialized = JSON.stringify(body);
        expect(serialized).not.toMatch(/sdk|api\.proton|localhost|stack|Error:/i);
    });

    test('carries the caller-provided ref unchanged', () => {
        expect(sanitizedErrorBody('deadbeef').ref).toBe('deadbeef');
    });

    test('ref is a short non-empty string', () => {
        const body = sanitizedErrorBody('a1b2c3d4');
        expect(body.ref.length).toBeGreaterThan(0);
        expect(body.ref.length).toBeLessThanOrEqual(16);
    });
});

describe('withTimeoutSignal', () => {
    test('aborts the returned signal after the timeout elapses', async () => {
        const inner = new AbortController().signal;
        const { signal, clear } = withTimeoutSignal(inner, 20);
        try {
            expect(signal.aborted).toBe(false);
            await Bun.sleep(60);
            expect(signal.aborted).toBe(true);
        } finally {
            clear();
        }
    });

    test('aborts when the inner signal aborts', () => {
        const controller = new AbortController();
        const { signal, clear } = withTimeoutSignal(controller.signal, 10_000);
        try {
            expect(signal.aborted).toBe(false);
            controller.abort();
            expect(signal.aborted).toBe(true);
        } finally {
            clear();
        }
    });

    test('clear() prevents the timeout from firing', async () => {
        const inner = new AbortController().signal;
        const { signal, clear } = withTimeoutSignal(inner, 20);
        clear();
        await Bun.sleep(60);
        expect(signal.aborted).toBe(false);
    });

    test('clear() is idempotent', () => {
        const inner = new AbortController().signal;
        const { signal, clear } = withTimeoutSignal(inner, 10_000);
        clear();
        clear();
        expect(signal.aborted).toBe(false);
    });

    test('handles an already-aborted inner signal', () => {
        const controller = new AbortController();
        controller.abort();
        const { signal, clear } = withTimeoutSignal(controller.signal, 10_000);
        try {
            expect(signal.aborted).toBe(true);
        } finally {
            clear();
        }
    });
});

describe('BRIDGE_APP_VERSION', () => {
    test('identifies a third-party client, never the official CLI', () => {
        expect(BRIDGE_APP_VERSION).toMatch(/^external-drive-[a-z_]+@\d+\.\d+\.\d+-(stable|beta|alpha)$/);
    });
});

describe('summarizeEvents', () => {
    test('no event keeps the cursor', () => {
        expect(summarizeEvents([], 'e1')).toEqual({ eventId: 'e1', refresh: false, changed: [], removed: [] });
    });

    test('keeps the last state of each node and advances the cursor', () => {
        const out = summarizeEvents(
            [
                { type: 'node_created', eventId: 'e2', nodeUid: 'a', isTrashed: false },
                { type: 'node_updated', eventId: 'e3', nodeUid: 'b', isTrashed: true },
                { type: 'node_updated', eventId: 'e4', nodeUid: 'a', isTrashed: true },
                { type: 'node_updated', eventId: 'e5', nodeUid: 'b', isTrashed: false },
                { type: 'node_deleted', eventId: 'e6', nodeUid: 'c' },
            ],
            'e1',
        );
        expect(out).toEqual({ eventId: 'e6', refresh: false, changed: ['b'], removed: ['a', 'c'] });
    });

    test('fast forward only moves the cursor', () => {
        expect(summarizeEvents([{ type: 'fast_forward', eventId: 'e9' }], null).eventId).toBe('e9');
    });

    test('tree refresh asks for a full scan; tree removal does too without moving the cursor', () => {
        expect(summarizeEvents([{ type: 'tree_refresh', eventId: 'e9' }], 'e1')).toMatchObject({ refresh: true, eventId: 'e9' });
        expect(summarizeEvents([{ type: 'tree_remove', eventId: 'none' }], 'e1')).toMatchObject({ refresh: true, eventId: 'e1' });
    });
});

describe('isValidEventId', () => {
    test('accepts opaque ids, rejects path and query characters', () => {
        expect(isValidEventId('ACXDmTaBub14w-_==')).toBe(true);
        for (const bad of ['', '../x', 'a?b', 'a/b', 'x'.repeat(257)]) expect(isValidEventId(bad)).toBe(false);
    });
});

describe('tagNames', () => {
    test('maps known tags, keeps unknown numbers, tolerates none', () => {
        expect(tagNames([1, 5, 42])).toEqual(['Screenshots', 'Selfies', '42']);
        expect(tagNames(undefined)).toEqual([]);
    });
});
