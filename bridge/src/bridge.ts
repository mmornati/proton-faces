/**
 * proton-faces bridge
 *
 * A small HTTP service that wraps the Proton Drive SDK and exposes the three
 * operations the Python indexer needs:
 *
 *   GET  /health                 →  {"ok": true, "loggedIn": bool}
 *   GET  /cache                  →  {files:[{name,size,mtime}], uptimeSec}
 *                                     reports the on-disk SDK caches so the
 *                                     admin "stale cache" check can detect a
 *                                     hung getFileDownloader without scraping
 *                                     logs.
 *   POST /cache/clear            →  {ok, removed:[...], failed:[...]} — unlinks
 *                                     the SDK caches in DATA_DIR and exits with
 *                                     code 1 so compose restarts us with a fresh
 *                                     cache (fixes the "stale cache after a
 *                                     Proton incident" hang). Files that failed
 *                                     to unlink (EACCES/EIO, not ENOENT) are
 *                                     reported in `failed` so the caller knows
 *                                     the clear was incomplete.
 *   GET  /timeline               →  array of photo nodes (uid, name, captureTime, sha1, mediaType)
 *   POST /nodes                   →  body {"uids": [...]} → array of photo nodes
 *                                     for the requested uids (used by the
 *                                     indexer's reclaim path)
 *   GET  /events?since=<id>      →  {eventId, refresh, changed: [uid], removed: [uid]} since that
 *                                     cursor; without `since`, just the current cursor
 *   GET  /albums                 →  array of {uid, name}
 *   POST /thumbnails             →  body {"uids": [...]} → downloads Type1 (512px) thumbnails
 *                                   into DATA_DIR/work/<uid>.webp, returns results
 *   GET  /photo/{uid}/full       →  streams the full-resolution photo (on-demand, read-only)
 *
 * It is compiled as the "entry point" of the Proton Drive CLI repository, so it
 * reuses the CLI's own `init()` machinery (auth, crypto, cache, feature flags).
 */

import { init } from './init';
import type { PhotoNode } from '@protontech/drive-sdk';
import { ThumbnailType } from '@protontech/drive-sdk';
import { mkdir, open, readdir, rename, stat, unlink, writeFile } from 'node:fs/promises';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { createRateLimiter, extractRetryAfter, noteRetryAfterIfPresent, RateLimitQueueFullError, type TokenBucket, upstreamUnavailableRetryAfter } from './rateLimit';
import { BRIDGE_APP_VERSION, CACHE_FILE_GLOB, classifyMediaType, clearCacheFiles, type DriveEventLike, exceedsVideoTempCap, headResponseHeaders, isValidEventId, isValidUid, MAX_UID_BATCH, nodeToJson, parseJsonBody, parseRange, sanitizedErrorBody, STALE_WORK_FILE_GLOB, summarizeEvents, sweepStaleWorkFiles, tagNames, withTimeoutSignal } from './helpers';

const PORT = Number(process.env.PORT ?? 8090);
const BRIDGE_HOST = process.env.BRIDGE_HOST ?? '0.0.0.0';
const DATA_DIR = process.env.DATA_DIR ?? '/data';
const FULL_RES_TIMEOUT_MS = Number(process.env.PROTON_BRIDGE_FULL_RES_TIMEOUT_MS ?? 5 * 60_000);
const TIMELINE_TIMEOUT_MS = Number(process.env.PROTON_BRIDGE_TIMELINE_TIMEOUT_MS ?? 30 * 60_000);
const NODES_TIMEOUT_MS = Number(process.env.PROTON_BRIDGE_NODES_TIMEOUT_MS ?? 5 * 60_000);
const ALBUMS_TIMEOUT_MS = Number(process.env.PROTON_BRIDGE_ALBUMS_TIMEOUT_MS ?? 5 * 60_000);
const THUMBNAILS_TIMEOUT_MS = Number(process.env.PROTON_BRIDGE_THUMBNAILS_TIMEOUT_MS ?? 5 * 60_000);
// Optional cap on the temp file a video full-res request may materialize to
// disk (issue #62). 0/unset = no cap (historical behavior). When set and the
// node's claimed size exceeds it, the bridge refuses with 507 before any
// download starts, so a multi-GB video can never exhaust a shared volume.
const MAX_VIDEO_TEMP_BYTES = Number(process.env.PROTON_BRIDGE_MAX_VIDEO_TEMP_BYTES ?? 0);
const BRIDGE_TOKEN = process.env.BRIDGE_TOKEN ?? '';
// Explicit opt-out of bridge auth for loopback-only dev setups. Without it an
// empty BRIDGE_TOKEN refuses to start (fail closed) unless the bridge binds a
// loopback address — every route but /health streams the whole photo library.
const BRIDGE_AUTH_DISABLED = process.env.BRIDGE_AUTH_DISABLED === '1';
// Age past which a work/*.full temp file is considered orphaned by the
// periodic sweep. Must exceed the full-res handler deadline so a slow but
// live download is never unlinked out from under its writer.
const WORK_SWEEP_MAX_AGE_MS = Math.max(15 * 60_000, 2 * FULL_RES_TIMEOUT_MS);
const WORK_SWEEP_INTERVAL_MS = 30 * 60_000;
// Full Proton SDK console logging (per-block download detail, upstream debug
// statements). Default OFF — the SDK's unaudited log statements are noisy and
// widen the blast radius for accidental secret logging. Set to '1' only when
// troubleshooting a bridge issue.
const BRIDGE_SDK_LOGS = process.env.BRIDGE_SDK_LOGS === '1';
// Max time SIGTERM waits for in-flight requests to drain before forcing an
// exit. A long full-res download must not block `docker stop` forever.
const SHUTDOWN_GRACE_MS = 10_000;

let server: ReturnType<typeof Bun.serve> | null = null;
let activeLimiter: TokenBucket | null = null;

// Constant-time comparison to prevent timing attacks on the bridge token.
// Returns true when both strings are equal, false otherwise.
function timingSafeEqual(a: string, b: string): boolean {
    if (a.length !== b.length) return false;
    let result = 0;
    for (let i = 0; i < a.length; i++) {
        result |= a.charCodeAt(i) ^ b.charCodeAt(i);
    }
    return result === 0;
}

function isLoopback(host: string): boolean {
    return host === '127.0.0.1' || host === 'localhost' || host === '::1';
}

// Validate the BRIDGE_TOKEN on every request except GET /health (needed for
// compose healthchecks). Returns true when the request is authorized.
function isAuthorized(request: Request, url: URL): boolean {
    // /health is always open for compose healthchecks
    if (url.pathname === '/health') return true;
    // Empty token: only allowed when the operator opted out explicitly or
    // the bridge is loopback-only (main() refuses to start otherwise).
    if (!BRIDGE_TOKEN) return BRIDGE_AUTH_DISABLED || isLoopback(BRIDGE_HOST);
    const header = request.headers.get('authorization') ?? '';
    return timingSafeEqual(header, `Bearer ${BRIDGE_TOKEN}`);
}

// SDK writes its on-disk caches into DATA_DIR (PROTON_DRIVE_CACHE_DIR=/data
// in the Dockerfile). Two known files today — crypto keys and encrypted
// entity blobs — plus their SQLite WAL/SHM siblings. Globbing the whole
// `cache-*.sqlite*` family keeps the helper future-proof: if the SDK adds
// another cache file later, "clear cache" still picks it up. The session
// file (auth-session.json) and work/ are NOT matched, so authentication
// state survives a clear.

// Cache-control knobs for the admin "stale cache" check. We report the
// cache files' sizes + mtimes so the Python admin check can flag a
// hung/stale SDK without having to scrape logs.
async function reportCache(): Promise<{ files: Array<{ name: string; size: number; mtime: number }>; uptimeSec: number }> {
    const files: Array<{ name: string; size: number; mtime: number }> = [];
    try {
        for (const name of await readdir(DATA_DIR)) {
            if (!CACHE_FILE_GLOB.test(name)) continue;
            try {
                const st = await stat(path.join(DATA_DIR, name));
                files.push({ name, size: st.size, mtime: Math.floor(st.mtimeMs / 1000) });
            } catch {
                // file vanished between readdir and stat (e.g. concurrent
                // SDK writer rotating the WAL) — skip silently
            }
        }
    } catch {
        // DATA_DIR unreadable — return what we have (likely empty)
    }
    files.sort((a, b) => a.name.localeCompare(b.name));
    return { files, uptimeSec: Math.floor(process.uptime()) };
}

// Unlink every cache-*.sqlite* in DATA_DIR. Best-effort: a file that's
// already gone (rotation in flight, etc.) is treated as "removed" so the
// caller still gets a clean response. The SDK may have these open, but on
// Linux unlinking an open file is safe — the inode is freed only when the
// SDK closes its handles, and the SDK will simply recreate a fresh empty
// DB on the next write after restart.
//
// Any other unlink error (EACCES, EIO, …) is NOT counted as removed: it is
// logged and returned in `failed` so the caller can tell the operator the
// clear was incomplete instead of reporting a clean sweep (issue #67).
async function clearCache(): Promise<{ removed: string[]; failed: string[] }> {
    let names: string[] = [];
    try {
        names = (await readdir(DATA_DIR)).filter((name) => CACHE_FILE_GLOB.test(name));
    } catch (err) {
        console.error('[bridge] failed to list cache files:', err);
        return { removed: [], failed: [] };
    }
    const { removed, failed } = await clearCacheFiles(names, async (name) => {
        await Bun.file(path.join(DATA_DIR, name)).unlink();
    });
    for (const name of failed) {
        console.error(`[bridge] failed to unlink cache file: ${name}`);
    }
    return { removed, failed };
}

async function ensureLoggedIn(ctx: Awaited<ReturnType<typeof init>>): Promise<Response> {
    const loggedIn = ctx.auth.isLoggedIn();
    if (!loggedIn) {
        return Response.json(
            { ok: false, error: 'Not logged in. Create a session file first (see README).' },
            { status: 401 },
        );
    }
    return Response.json({ ok: true, loggedIn });
}

async function fetchTimeline(ctx: Awaited<ReturnType<typeof init>>, limiter: TokenBucket, url: URL | undefined, request: Request, idsOnly = false): Promise<Response> {
    const limit = url ? Number(url.searchParams.get('limit') ?? 0) : 0;

    // A full library timeline can take many minutes to paginate AND to
    // decrypt node keys. We must stream the result as newline-delimited JSON
    // so bytes keep flowing on the connection the whole time — otherwise Bun's
    // idleTimeout closes it mid-fetch (clients see 'Server disconnected').
    //
    // Lines starting with '#' are progress/keep-alive comments; the client
    // skips them. Every node is one JSON line.
    //
    // Bound the whole operation: abort when the client disconnects or when the
    // timeline deadline passes, so a stalled SDK pagination/decrypt loop can't
    // hold this handler (and its rate-limiter slot) open forever.
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(TIMELINE_TIMEOUT_MS)]);
    // Acquire BEFORE the Response is constructed: once the 200 + stream is
    // returned, a RateLimitQueueFullError inside start() can only truncate the
    // body — the top-level 503 + Retry-After handler is unreachable there.
    await limiter.acquire();
    // Pull the first page before the 200 goes out: a Proton outage usually
    // fails the very first request, and only here can it still become a
    // proper 503 (later failures can only cut the stream short).
    const timeline = ctx.photosSdk.iterateTimeline(signal)[Symbol.asyncIterator]();
    const first = await timeline.next();
    const items = (async function* () {
        try {
            if (first.done) return;
            yield first.value;
            for (let r = await timeline.next(); !r.done; r = await timeline.next()) yield r.value;
        } finally {
            await timeline.return?.();
        }
    })();
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
            const send = (line: string) => controller.enqueue(encoder.encode(`${line}\n`));
            try {
                const uids: string[] = [];
                let collected = 0;
                let lastPing = Date.now();
                for await (const item of items) {
                    if (limit > 0 && collected >= limit) {
                        break;
                    }
                    if (idsOnly) {
                        send(JSON.stringify({ uid: item.nodeUid, captureTime: item.captureTime.toISOString(), tags: tagNames(item.tags) }));
                    } else {
                        uids.push(item.nodeUid);
                    }
                    collected++;
                    if (Date.now() - lastPing > 15000) {
                        send(`# progress: collected ${collected} uids`);
                        lastPing = Date.now();
                    }
                }

                if (!idsOnly) {
                    let count = 0;
                    await limiter.acquire();
                    for await (const node of ctx.photosSdk.iterateNodes(uids, signal)) {
                        if ('missingUid' in node) {
                            send(JSON.stringify({ uid: node.missingUid, missing: true }));
                        } else {
                            send(JSON.stringify(nodeToJson(node as PhotoNode)));
                        }
                        count++;
                        if (Date.now() - lastPing > 15000) {
                            send(`# progress: ${count}/${uids.length} nodes`);
                            lastPing = Date.now();
                        }
                    }
                }

                // Terminal sentinel: the client verifies that the number of uid
                // rows it parsed matches this count, so a silently-truncated
                // stream is detected instead of being mistaken for "no photos".
                send(`# done: ${collected}`);
                controller.close();
            } catch (error) {
                noteRetryAfterIfPresent(limiter, error);
                controller.error(error);
            }
        },
    });

    return new Response(stream, { headers: { 'Content-Type': 'application/x-ndjson' } });
}

async function fetchNodes(ctx: Awaited<ReturnType<typeof init>>, limiter: TokenBucket, body: unknown, request: Request): Promise<Response> {
    const { uids } = (body ?? {}) as { uids?: unknown };
    if (!Array.isArray(uids) || uids.length === 0) {
        return Response.json({ ok: false, error: 'Expected {"uids": [...]}' }, { status: 400 });
    }
    if (uids.length > MAX_UID_BATCH) {
        return Response.json(
            { ok: false, error: `Too many uids (max ${MAX_UID_BATCH})` },
            { status: 400 },
        );
    }
    if (!uids.every(isValidUid)) {
        return Response.json({ ok: false, error: 'Invalid uid in request' }, { status: 400 });
    }

    // Abort when the client disconnects or the node-lookup deadline passes.
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(NODES_TIMEOUT_MS)]);
    // See fetchTimeline: acquire before the Response exists so queue-full
    // backpressure surfaces as a 503, not a truncated 200.
    await limiter.acquire();
    const encoder = new TextEncoder();
    const stream = new ReadableStream<Uint8Array>({
        async start(controller) {
            const send = (line: string) => controller.enqueue(encoder.encode(`${line}\n`));
            try {
                let count = 0;
                for await (const node of ctx.photosSdk.iterateNodes(uids, signal)) {
                    if ('missingUid' in node) {
                        send(JSON.stringify({ uid: node.missingUid, missing: true }));
                    } else {
                        send(JSON.stringify(nodeToJson(node as PhotoNode)));
                    }
                    count++;
                }
                controller.close();
            } catch (error) {
                noteRetryAfterIfPresent(limiter, error);
                controller.error(error);
            }
        },
    });

    return new Response(stream, { headers: { 'Content-Type': 'application/x-ndjson' } });
}

let photosScopeId: string | null = null;

/**
 * Changes in the photos volume since the caller's cursor. One upstream request
 * when nothing happened, against ~160 to list an 80k timeline. The SDK also
 * refreshes its own node cache from these events.
 */
async function handleEvents(ctx: Awaited<ReturnType<typeof init>>, url: URL, request: Request, limiter: TokenBucket): Promise<Response> {
    const since = url.searchParams.get('since') || null;
    if (since !== null && !isValidEventId(since)) {
        return Response.json({ ok: false, error: 'invalid since' }, { status: 400 });
    }
    await limiter.acquire();
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(ALBUMS_TIMEOUT_MS)]);
    try {
        photosScopeId ??= (await ctx.photosSdk.getMyPhotosRootFolder()).treeEventScopeId;
        const events: DriveEventLike[] = [];
        for await (const event of ctx.photosSdk.iterateEvents(photosScopeId, since ?? undefined, signal)) {
            events.push(event as DriveEventLike);
        }
        return Response.json(summarizeEvents(events, since));
    } catch (error) {
        noteRetryAfterIfPresent(limiter, error);
        throw error;
    }
}

async function fetchAlbums(ctx: Awaited<ReturnType<typeof init>>, limiter: TokenBucket, request: Request): Promise<Response> {
    const albums: { uid: string; name: string }[] = [];
    await limiter.acquire();
    // Bound album iteration so a stalled SDK pagination can't hang this
    // handler, and stop when the client goes away.
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(ALBUMS_TIMEOUT_MS)]);
    try {
        for await (const node of ctx.photosSdk.iterateAlbums(signal)) {
            if ('missingUid' in node) continue;
            const a = node as PhotoNode;
            albums.push({ uid: a.uid, name: a.name.value ?? a.name.key });
        }
    } catch (error) {
        noteRetryAfterIfPresent(limiter, error);
        throw error;
    }
    return Response.json({ ok: true, albums });
}

async function fetchThumbnails(ctx: Awaited<ReturnType<typeof init>>, limiter: TokenBucket, body: unknown, request: Request): Promise<Response> {
    const { uids } = (body ?? {}) as { uids?: unknown };
    if (!Array.isArray(uids) || uids.length === 0) {
        return Response.json({ ok: false, error: 'Expected {"uids": [...]}' }, { status: 400 });
    }
    if (uids.length > MAX_UID_BATCH) {
        return Response.json(
            { ok: false, error: `Too many uids (max ${MAX_UID_BATCH})` },
            { status: 400 },
        );
    }
    if (!uids.every(isValidUid)) {
        return Response.json({ ok: false, error: 'Invalid uid in request' }, { status: 400 });
    }

    const workDir = path.join(DATA_DIR, 'work');
    await mkdir(workDir, { recursive: true });

    const results: { uid: string; ok: boolean; error?: string }[] = [];
    const pending: string[] = [];
    for (const uid of uids) {
        const dest = path.join(workDir, `${uid}.webp`);
        // Belt-and-braces: even with isValidUid, never write outside workDir.
        if (!path.resolve(dest).startsWith(path.resolve(workDir) + path.sep)) {
            return Response.json({ ok: false, error: 'Invalid uid in request' }, { status: 400 });
        }
        // Skip if we already have this thumbnail (resumability).
        if (await Bun.file(dest).exists()) {
            results.push({ uid, ok: true });
        } else {
            pending.push(uid);
        }
    }

    await limiter.acquire();
    // Bound thumbnail iteration so a stalled SDK download queue can't hold this
    // handler (and its rate-limiter slot) open indefinitely, and stop when the
    // client goes away.
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(THUMBNAILS_TIMEOUT_MS)]);
    try {
        for await (const result of ctx.photosSdk.iterateThumbnails(pending, ThumbnailType.Type1, signal)) {
            if (result.ok) {
                const dest = path.join(workDir, `${result.nodeUid}.webp`);
                const tmp = path.join(workDir, `${result.nodeUid}.webp.tmp-${randomUUID()}`);
                try {
                    await writeFile(tmp, result.thumbnail);
                    await rename(tmp, dest);
                } catch (e) {
                    // Clean up the temp file on error; ignore unlink failures.
                    await unlink(tmp).catch(() => {});
                    results.push({ uid: result.nodeUid, ok: false, error: String(e) });
                    continue;
                }
                results.push({ uid: result.nodeUid, ok: true });
            } else {
                results.push({ uid: result.nodeUid, ok: false, error: result.error });
            }
        }
    } catch (error) {
        // On abort/timeout, surface a 500 instead of a partial-success payload
        // so the client can distinguish "some thumbnails failed" from "the
        // whole batch was abandoned".
        noteRetryAfterIfPresent(limiter, error);
        if (signal.aborted) {
            return Response.json(
                { ok: false, error: `Thumbnail iteration timed out after ${THUMBNAILS_TIMEOUT_MS}ms` },
                { status: 500 },
            );
        }
        throw error;
    }

    return Response.json({ ok: true, results });
}

async function streamFullPhoto(ctx: Awaited<ReturnType<typeof init>>, limiter: TokenBucket, url: URL, request: Request): Promise<Response> {
    const uid = url.pathname.split('/')[2];
    if (!isValidUid(uid)) {
        return Response.json({ ok: false, error: 'Missing or invalid photo uid' }, { status: 400 });
    }

    // Resolve the real MIME type from the node (preferred) so the browser
    // picks the right codec instead of guessing from .webp/.jpg extensions.
    // Bound the lookup so a stalled node decrypt can't delay the response.
    // Also capture the claimed size so HEAD can be answered from metadata
    // without downloading the file (issue #62).
    let mediaType: string | null = null;
    let claimedSize: number | null = null;
    // One token gates the whole request — metadata lookup and the heavy
    // download below — so the limiter actually throttles the expensive part.
    // A queue-full error here propagates to the route's 503 handler instead
    // of being swallowed by the metadata catch below.
    await limiter.acquire();
    try {
        for await (const node of ctx.photosSdk.iterateNodes([uid], AbortSignal.timeout(FULL_RES_TIMEOUT_MS))) {
            if (!('missingUid' in node)) {
                const photoNode = node as PhotoNode;
                mediaType = photoNode.mediaType ?? null;
                claimedSize = photoNode.activeRevision?.claimedSize ?? photoNode.activeRevision?.storageSize ?? null;
            }
            break;
        }
    } catch (error) {
        // The node lookup failed (e.g. a stalled decrypt). Don't swallow it
        // silently — log it so a mis-served file has a diagnostic signal. The
        // file is still served below as "unknown" (issue #66).
        console.warn(`[bridge] full photo ${uid}: node metadata lookup failed; serving as unknown:`, error);
    }

    const { kind, contentType } = classifyMediaType(mediaType);
    const isVideo = kind === 'video';
    const isImage = kind === 'image';
    const isUnknown = kind === 'unknown';
    if (isUnknown) {
        console.warn(`[bridge] full photo ${uid}: unknown media type (${mediaType ?? 'null'}); serving as application/octet-stream`);
    }

    // HEAD is answered entirely from node metadata — no downloader, no temp
    // file. Videos advertise the claimed size (Content-Length + Accept-Ranges,
    // honoring Range like the GET path); images omit Content-Length to match
    // the live-stream GET response, which deliberately sends none. This is
    // what makes `curl -I` on a multi-GB video return instantly (issue #62).
    if (request.method === 'HEAD') {
        const { status, headers } = headResponseHeaders(uid, contentType, isVideo ? claimedSize : null, request.headers.get('range'));
        return new Response(null, { status, headers });
    }

    // The client can bound how long we hold a download queue slot for it via
    // `X-Timeout-Ms`. When the browser/API gives up (e.g. the app's 30s hard
    // timeout), a long-lived SDK download would otherwise keep its slot in the
    // SDK's 5-slot DownloadQueue occupied for up to FULL_RES_TIMEOUT_MS,
    // starving every other full-res request until the bridge is restarted.
    // Clamping the AbortSignal to the client's patience frees the slot quickly.
    const requestedTimeoutMs = Number(request.headers.get('x-timeout-ms'));
    const timeoutMs = Number.isFinite(requestedTimeoutMs) && requestedTimeoutMs > 0
        ? Math.min(FULL_RES_TIMEOUT_MS, requestedTimeoutMs)
        : FULL_RES_TIMEOUT_MS;

    // Combine the client disconnect signal with the timeout so the download
    // aborts promptly when the client disconnects (e.g. fast grid scrolling)
    // instead of holding a DownloadQueue slot until the timeout fires. Unlike
    // AbortSignal.timeout(), the timer is referenceable and cleared once the
    // download settles, so an early completion doesn't keep a 5-minute timer
    // pending.
    const timeout = withTimeoutSignal(request.signal, timeoutMs);
    let downloader: Awaited<ReturnType<typeof ctx.photosSdk.getFileDownloader>>;
    try {
        downloader = await ctx.photosSdk.getFileDownloader(uid, timeout.signal);
    } catch (err) {
        timeout.clear();
        throw err;
    }

    // Optional guard against materializing a huge file to disk (issue #62).
    // When PROTON_BRIDGE_MAX_VIDEO_TEMP_BYTES is set and the node's claimed
    // size exceeds it, refuse with 507 before any byte is downloaded — the
    // temp file is never created. Applies to videos and unknown files (both
    // materialize to a temp file); images stream live and never hit this. An
    // unknown claimed size bypasses the check (can't guard what we don't
    // know). HEAD never reaches here.
    if ((isVideo || isUnknown) && exceedsVideoTempCap(downloader.getClaimedSizeInBytes() ?? claimedSize, MAX_VIDEO_TEMP_BYTES)) {
        return Response.json(
            { ok: false, error: 'file exceeds MAX_VIDEO_TEMP_BYTES cap' },
            { status: 507 },
        );
    }

    if (isImage) {
        // Images stream live straight from Proton — no temp file on disk. This
        // avoids the clobber/partial-write races on a shared temp path that
        // broke concurrent opens (and is the regression this replaces) and adds
        // only download latency, no disk round-trip. <img> doesn't need Range.
        //
        // NOTE: we deliberately do NOT send Content-Length — getClaimedSizeInBytes()
        // can differ from the actually-decrypted byte count, and a mismatched
        // Content-Length makes clients think the stream was truncated. Chunked
        // transfer avoids that.
        const stream = new ReadableStream<Uint8Array>({
            async start(controller) {
                const writable = new WritableStream<Uint8Array>({
                    write(chunk) {
                        controller.enqueue(chunk);
                    },
                    close() {
                        controller.close();
                    },
                    abort(err) {
                        controller.error(err);
                    },
                });

                try {
                    const dlController = downloader.downloadToStream(writable);
                    await dlController.completion();
                    controller.close();
                } catch (err) {
                    controller.error(err);
                } finally {
                    timeout.clear();
                }
            },
            cancel() {
                // The client disconnected (e.g. browser abandoned an <img> load
                // while scrolling fast through the grid). The download is already
                // aborted via request.signal → timeout.signal → getFileDownloader,
                // but the cancel handler is a belt-and-suspenders guard in case
                // the stream is cancelled through other paths.
                timeout.clear();
            },
        });

        return new Response(stream, {
            headers: {
                'Content-Type': contentType,
                'Cache-Control': 'no-store',
                'X-Photo-Uid': uid,
            },
        });
    }

    // Videos need HTTP Range for seeking (HTML5 <video> requires it — without
    // Range support the browser must download the whole file before play). We
    // buffer the decrypted bytes to a per-request temp file and stream it back,
    // honoring `Range` so the player only pulls the bytes it needs. Unknown
    // files (metadata lookup failed) take this same path so a video whose
    // mediaType was never resolved still gets Range support (issue #66).
    //
    // The path is unique per request (randomUUID) so concurrent opens of the same
    // uid never clobber each other. We fsync + size-check before serving so a
    // partially-written file (client abort) is never handed out, and we unlink
    // the temp file once the response body finishes (or the client disconnects).
    const workDir = path.join(DATA_DIR, 'work');
    await mkdir(workDir, { recursive: true });
    const tmp = path.join(workDir, `${uid}-${randomUUID()}.full`);

    try {
        // The SDK FileDownloader has no downloadToPath() method at this SDK pin
        // (cli/v0.9.0). Mirror the CLI's own downloadToPath helper (see
        // cli/src/commands/fileSystem/downloadOperations.ts): wrap Bun's file
        // writer as a WritableStream and stream into it via downloadToStream().
        // Beyond API compat this matters for queue health — the SDK
        // DownloadQueue slot we hold is only released when a download settles,
        // so actually starting the download (instead of throwing on a
        // nonexistent method before any download begins) stops the 5-slot queue
        // from leaking and starving every /photo/{uid}/full request.
        const sink = Bun.file(tmp).writer();
        const writable = new WritableStream<Uint8Array>({
            write(chunk) {
                sink.write(chunk);
            },
            close() {
                sink.end();
            },
            abort(err) {
                sink.end(err instanceof Error ? err : new Error(String(err)));
            },
        });

        try {
            const dlController = downloader.downloadToStream(writable);
            await dlController.completion();
        } catch (err) {
            await sink.end(err instanceof Error ? err : new Error(String(err))).catch(() => {});
            throw err;
        } finally {
            timeout.clear();
        }
        await sink.end();

        const handle = await open(tmp, 'r');
        try {
            await handle.datasync();
        } finally {
            await handle.close();
        }

        const file = Bun.file(tmp);
        const size = (await file.stat()).size;
        if (size === 0) {
            throw new Error('downloaded video is empty');
        }

        // Parse a single `Range: bytes=start-end | start- | -suffix` header so
        // the browser can seek. Unsupported forms fall back to serving the full
        // body (200), matching common static-server behavior.
        const parsed = parseRange(request.headers.get('range'), size);
        if (parsed?.status === 416) {
            await file.unlink();
            return new Response(null, {
                status: 416,
                headers: { 'Content-Range': parsed.contentRange ?? `bytes */${size}` },
            });
        }
        const start = parsed?.range?.start ?? 0;
        const end = parsed?.range?.end ?? size - 1;
        const status = parsed?.status ?? 200;

        const length = end - start + 1;
        const headers: Record<string, string> = {
            'Cache-Control': 'no-store',
            'X-Photo-Uid': uid,
            'Content-Type': contentType,
            'Content-Length': String(length),
            'Accept-Ranges': 'bytes',
        };
        if (status === 206) headers['Content-Range'] = `bytes ${start}-${end}/${size}`;

        if (request.method === 'HEAD') {
            await file.unlink();
            return new Response(null, { status, headers });
        }

        const body = new ReadableStream<Uint8Array>({
            async start(controller) {
                const reader = file.slice(start, end + 1).stream().getReader();
                try {
                    while (true) {
                        const { done, value } = await reader.read();
                        if (done) break;
                        controller.enqueue(value);
                    }
                    controller.close();
                } catch (err) {
                    controller.error(err);
                } finally {
                    await file.unlink().catch(() => {});
                }
            },
        });

        return new Response(body, { status, headers });
    } catch (err) {
        timeout.clear();
        await Bun.file(tmp).unlink().catch(() => {});
        const ref = randomUUID().slice(0, 8);
        console.error(`[bridge] full photo ref=${ref}:`, err);
        return Response.json(sanitizedErrorBody(ref), { status: 502 });
    }
}

// Remove work/*.full temps older than `maxAgeMs`. Safe to call while
// downloads are in flight as long as maxAgeMs exceeds the full-res deadline.
async function sweepAgedWorkFiles(maxAgeMs: number): Promise<number> {
    const workDir = path.join(DATA_DIR, 'work');
    const entries: Array<{ name: string; mtimeMs: number }> = [];
    try {
        for (const name of await readdir(workDir)) {
            if (!STALE_WORK_FILE_GLOB.test(name)) continue;
            try {
                const st = await stat(path.join(workDir, name));
                entries.push({ name, mtimeMs: st.mtimeMs });
            } catch {
                // vanished between readdir and stat — skip
            }
        }
    } catch {
        return 0;
    }
    let removed = 0;
    for (const name of sweepStaleWorkFiles(entries, Date.now(), maxAgeMs)) {
        try {
            await Bun.file(path.join(workDir, name)).unlink();
            removed++;
            console.log(`[bridge] removed aged work file: ${name}`);
        } catch {
            // best-effort
        }
    }
    return removed;
}

// Best-effort removal of every work/*.full temp file. Only call when no
// download is in-flight (startup sweep, /cache/clear, or after the server has
// drained); a *.full file mid-write would otherwise be deleted out from under
// the writer.
async function sweepWorkDir(): Promise<void> {
    const workDir = path.join(DATA_DIR, 'work');
    try {
        for (const name of await readdir(workDir)) {
            if (!STALE_WORK_FILE_GLOB.test(name)) continue;
            try {
                await Bun.file(path.join(workDir, name)).unlink();
            } catch {
                // best-effort
            }
        }
    } catch {
        // workDir doesn't exist — nothing to sweep
    }
}

// A rejection from SDK background work (token refresh, telemetry) is
// non-fatal — log it with context and keep serving instead of letting the
// runtime default terminate the process.
process.on('unhandledRejection', (reason) => {
    console.error('[bridge] unhandledRejection:', reason);
});

// An uncaught exception means process state is undefined — log and exit 1
// (compose restarts us) rather than continue in a corrupt state.
process.on('uncaughtException', (error) => {
    console.error('[bridge] uncaughtException:', error);
    process.exit(1);
});

let shuttingDown = false;
// Drain in-flight requests on SIGTERM/SIGINT (docker stop) so no download is
// aborted mid-stream and no work/*.full temp file is orphaned. A 10s hard
// deadline keeps a long full-res download from blocking shutdown forever.
async function shutdown(signal: string): Promise<void> {
    if (shuttingDown) return;
    shuttingDown = true;
    console.log(
        `[bridge] ${signal} received; draining in-flight requests (${SHUTDOWN_GRACE_MS}ms deadline)`,
    );
    const deadline = setTimeout(() => {
        console.error(`[bridge] drain deadline (${SHUTDOWN_GRACE_MS}ms) exceeded; forcing exit`);
        process.exit(0);
    }, SHUTDOWN_GRACE_MS);
    activeLimiter?.close('bridge shutting down');
    try {
        await server?.stop();
    } catch (error) {
        console.error('[bridge] error while draining:', error);
    }
    clearTimeout(deadline);
    await sweepWorkDir();
    console.log('[bridge] shutdown complete; exiting 0');
    process.exit(0);
}

/**
 * `proton-bridge login`: browser sign-in that writes the session to the
 * configured credential store. Signing in from the bridge itself ties the
 * session to our own client identity instead of the official CLI's.
 */
async function login(ctx: Awaited<ReturnType<typeof init>>): Promise<void> {
    console.log('This is a third-party application not officially supported by Proton.');
    await ctx.auth.authViaWeb((signInUrl) => {
        console.log(`Open this address in a browser and sign in to Proton (valid for 10 minutes):\n\n${signInUrl}\n`);
    });
    console.log('Signed in; session saved.');
    process.exit(0);
}

async function main(): Promise<void> {
    const ctx = await init({
        clientUidPrefix: 'sdk-js-cli',
        appVersion: BRIDGE_APP_VERSION,
        sdkVersion: 'js@0.22.2',
        enablePersistedEvents: false,
        enableConsoleLog: BRIDGE_SDK_LOGS,
        enableMetrics: false,
        flags: {
            DriveSmallFileUpload: true,
        },
    });

    if (process.argv[2] === 'login') {
        await login(ctx);
        return;
    }

    console.log(`[bridge] init complete; session logged in: ${ctx.auth.isLoggedIn()}`);

    // Sweep orphaned work/*.full temp files left by a previous crash.
    // Any *.full file older than 5 minutes is stale — the container is
    // single-process so no concurrent writer could be using it. The age
    // check is a safety margin against racing a concurrently-starting old
    // process (impossible in practice but kept as defense-in-depth).
    const workDir = path.join(DATA_DIR, 'work');
    try {
        const entries: Array<{ name: string; mtimeMs: number }> = [];
        for (const name of await readdir(workDir)) {
            if (!STALE_WORK_FILE_GLOB.test(name)) continue;
            try {
                const st = await stat(path.join(workDir, name));
                entries.push({ name, mtimeMs: st.mtimeMs });
            } catch {
                // vanished between readdir and stat — skip
            }
        }
        const stale = sweepStaleWorkFiles(entries, Date.now(), 5 * 60 * 1000);
        for (const name of stale) {
            try {
                await Bun.file(path.join(workDir, name)).unlink();
                console.log(`[bridge] removed stale work file: ${name}`);
            } catch {
                // best-effort
            }
        }
        if (stale.length > 0) {
            console.log(`[bridge] sweep complete; removed ${stale.length} stale work file(s)`);
        }
    } catch {
        // workDir doesn't exist yet (first run) — nothing to sweep
    }

    // Periodic sweep for temps orphaned while running (a client abort that
    // raced the unlink, a crashed stream). Age-gated well past the full-res
    // deadline so an in-flight download is never touched. unref() keeps the
    // timer from holding the process open during shutdown.
    const periodic = setInterval(() => {
        sweepAgedWorkFiles(WORK_SWEEP_MAX_AGE_MS).catch((error) => {
            console.error('[bridge] periodic work sweep failed:', error);
        });
    }, WORK_SWEEP_INTERVAL_MS);
    periodic.unref?.();

    if (process.env.PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION === '1') {
        console.warn(
            '[bridge] WARNING: PROTON_DRIVE_SKIP_MANIFEST_VERIFICATION=1 — E2E manifest verification DISABLED; ' +
                'downloads are not cryptographically anchored to account keys. ' +
                'This is a workaround for the Bun 1.2 WASM OpenPGP hang (cryptoProxy.decryptMessage); ' +
                'set it to 0 to restore full E2E verification.',
        );
    }

    if (!BRIDGE_TOKEN && !BRIDGE_AUTH_DISABLED && !isLoopback(BRIDGE_HOST)) {
        console.error(
            '[bridge] BRIDGE_TOKEN is not set and BRIDGE_HOST is not loopback. Refusing to start: ' +
                'every route but /health streams the photo library. Set BRIDGE_TOKEN (openssl rand -hex 32), ' +
                'bind BRIDGE_HOST=127.0.0.1, or set BRIDGE_AUTH_DISABLED=1 to opt out explicitly.',
        );
        process.exit(1);
    }
    if (!BRIDGE_TOKEN) {
        console.warn('[bridge] WARNING: bridge auth disabled (no BRIDGE_TOKEN)');
    }

    const limiter = createRateLimiter();
    activeLimiter = limiter;

    server = Bun.serve({
        hostname: BRIDGE_HOST,
        port: PORT,
        // /timeline of a large library takes a while to paginate; /photo/*/full streams.
        idleTimeout: 255,
        // Cap request bodies so a peer can't push an unbounded uid array
        // (Bun's default is ~128MB). 1 MiB is plenty for a 5,000-uid batch.
        maxRequestBodySize: 1 << 20,
        async fetch(request: Request) {
            const url = new URL(request.url);
            // Auth check on every route except GET /health (compose healthcheck).
            if (!isAuthorized(request, url)) {
                return Response.json({ ok: false, error: 'Unauthorized' }, { status: 401 });
            }
            try {
                if (url.pathname === '/health') {
                    if (request.method !== 'GET') {
                        return new Response(null, { status: 405, headers: { Allow: 'GET' } });
                    }
                    return await ensureLoggedIn(ctx);
                }
                if (url.pathname === '/cache' && request.method === 'GET') {
                    // Authenticated like every route but /health. Reports
                    // cache file sizes/mtimes so the app's admin "stale
                    // cache" check works without scraping logs.
                    return Response.json({ ok: true, ...(await reportCache()) });
                }
                if (url.pathname === '/cache/clear' && request.method === 'POST') {
                    // Unlink the on-disk SDK caches and restart the
                    // container. compose's `restart: unless-stopped`
                    // policy will respawn the bridge with a fresh cache;
                    // the auth-session file is not in the cache glob so
                    // login state survives.
                    //
                    // Auth is required (unlike /cache GET) because this
                    // route can DoS the pipeline — see issue #38.
                    const res = await clearCache();
                    // Sweep stale work/*.full files before exiting so a
                    // crash-restart loop doesn't accumulate orphans.
                    await sweepWorkDir();
                    // Return the response FIRST, then drain + exit on the
                    // next tick. A synchronous process.exit() here killed
                    // the process before the body was flushed, so the admin
                    // UI reported "cache clear failed" on every success.
                    // Exit 0 (expected restart) instead of 1 (crash) so
                    // monitoring stays green.
                    setTimeout(() => {
                        shutdown('cache-clear').catch(() => process.exit(0));
                    }, 50);
                    return Response.json({ ok: true, ...res });
                }
                if (url.pathname === '/timeline') {
                    if (request.method !== 'GET') {
                        return new Response(null, { status: 405, headers: { Allow: 'GET' } });
                    }
                    return await fetchTimeline(ctx, limiter, url, request, false);
                }
                if (url.pathname === '/timeline/ids') {
                    if (request.method !== 'GET') {
                        return new Response(null, { status: 405, headers: { Allow: 'GET' } });
                    }
                    return await fetchTimeline(ctx, limiter, url, request, true);
                }
                if (url.pathname === '/nodes' && request.method === 'POST') {
                    const body = await parseJsonBody(request);
                    if (body === null) {
                        return Response.json({ ok: false, error: 'invalid JSON body' }, { status: 400 });
                    }
                    return await fetchNodes(ctx, limiter, body, request);
                }
                if (url.pathname === '/events' && request.method === 'GET') {
                    return await handleEvents(ctx, url, request, limiter);
                }
                if (url.pathname === '/albums') {
                    if (request.method !== 'GET') {
                        return new Response(null, { status: 405, headers: { Allow: 'GET' } });
                    }
                    return await fetchAlbums(ctx, limiter, request);
                }
                if (url.pathname === '/thumbnails' && request.method === 'POST') {
                    const body = await parseJsonBody(request);
                    if (body === null) {
                        return Response.json({ ok: false, error: 'invalid JSON body' }, { status: 400 });
                    }
                    return await fetchThumbnails(ctx, limiter, body, request);
                }
                const fullPhotoMatch = url.pathname.match(/^\/photo\/([^/]+)\/full$/);
                if (fullPhotoMatch) {
                    if (request.method !== 'GET' && request.method !== 'HEAD') {
                        return new Response(null, { status: 405, headers: { Allow: 'GET, HEAD' } });
                    }
                    return await streamFullPhoto(ctx, limiter, url, request);
                }
                return Response.json({ ok: false, error: 'Not found' }, { status: 404 });
            } catch (error) {
                const ref = randomUUID().slice(0, 8);
                console.error(`[bridge] error ref=${ref}:`, error);
                noteRetryAfterIfPresent(limiter, error);
                if (error instanceof RateLimitQueueFullError) {
                    // Backpressure: the limiter's parked-waiter queue is full.
                    // 503 is treated as transient/retryable by the Python client.
                    return Response.json(
                        { ok: false, error: 'rate limiter queue full — retry later' },
                        { status: 503, headers: { 'Retry-After': '1' } },
                    );
                }
                const retryAfter = extractRetryAfter(error);
                if (retryAfter !== null) {
                    // Upstream 429/503: surface it as a transient 503 with the
                    // upstream Retry-After instead of an opaque 500, so the
                    // Python side retries instead of flagging photos as errors.
                    return Response.json(
                        { ok: false, error: 'upstream rate limited — retry later', ref },
                        {
                            status: 503,
                            headers: {
                                'Retry-After': String(Math.max(1, Math.ceil(retryAfter))),
                                'X-Error-Message': 'upstream rate limited',
                            },
                        },
                    );
                }
                const unavailable = upstreamUnavailableRetryAfter(error);
                if (unavailable !== null) {
                    // Proton outage (5xx after the SDK's own retries, DNS
                    // failure): transient 503, so the indexer backs off and
                    // retries instead of logging an opaque 500.
                    return Response.json(
                        { ok: false, error: 'upstream unavailable — retry later', ref },
                        {
                            status: 503,
                            headers: {
                                'Retry-After': String(unavailable),
                                'X-Error-Message': 'upstream unavailable',
                            },
                        },
                    );
                }
                return Response.json(sanitizedErrorBody(ref), { status: 500 });
            }
        },
    });

    process.on('SIGTERM', () => shutdown('SIGTERM'));
    process.on('SIGINT', () => shutdown('SIGINT'));

    console.log(
        `[bridge] listening on ${BRIDGE_HOST}:${PORT} — set BRIDGE_HOST=127.0.0.1 for non-containerized use`,
    );
}

main().catch((error) => {
    console.error('[bridge] fatal:', error);
    process.exit(1);
});