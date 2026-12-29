/**
 * Pure, dependency-free helpers extracted from bridge.ts so they can be
 * unit-tested with `bun test` without pulling in the Proton Drive SDK.
 *
 * This module must NOT import anything (no `./init`, no `@protontech/drive-sdk`,
 * no node/bun builtins) — keep it a plain TypeScript module.
 *
 * @module helpers
 */

/**
 * Glob pattern matching stale work files (`<uid>-<uuid>.full`).
 *
 * The uid charset MUST match `isValidUid` below: real Proton uids look like
 * `PNR_…==~…==` (base64 padding + a `~` separator). An earlier version
 * omitted `=` and `~`, so the startup sweep never matched a real file and
 * orphaned multi-GB video temps accumulated on the shared data volume.
 */
export const STALE_WORK_FILE_GLOB = /^[A-Za-z0-9_=~-]+-[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}\.full$/;

/** Names of the SDK's numeric photo tags. */
export function tagNames(tags: Array<number> | undefined): string[] {
    return tags?.map((t) => PHOTO_TAGS[t] ?? String(t)) ?? [];
}

/** Tags Proton attaches to photos; map the numeric tag id to a human name. */
export const PHOTO_TAGS = ['Favorites', 'Screenshots', 'Videos', 'LivePhotos', 'MotionPhotos', 'Selfies', 'Portraits', 'Bursts', 'Panoramas', 'Raw'];

/**
 * Minimal structural shape of a Proton Drive SDK PhotoNode — enough for
 * `nodeToJson`. Structurally compatible with the real SDK type at build time.
 */
export interface PhotoNodeLike {
    uid: string;
    name: { value?: string; key: string };
    mediaType: string;
    photo?: {
        captureTime?: Date;
        albums?: Array<{ nodeUid: string }>;
        tags?: Array<number>;
        mainPhotoNodeUid?: string;
        relatedPhotoNodeUids?: string[];
    };
    activeRevision?: {
        claimedDigests?: { sha1?: string };
        claimedSize?: number;
        storageSize?: number;
    };
    creationTime?: Date;
    modificationTime?: Date;
}

/** Map a PhotoNode to the JSON shape the Python indexer consumes. */
export function nodeToJson(node: PhotoNodeLike): Record<string, unknown> {
    return {
        uid: node.uid,
        name: node.name.value ?? node.name.key,
        mediaType: node.mediaType,
        captureTime: node.photo?.captureTime ? node.photo.captureTime.toISOString() : null,
        albums: node.photo?.albums?.map((a) => a.nodeUid) ?? [],
        sha1: node.activeRevision?.claimedDigests?.sha1 ?? null,
        size: node.activeRevision?.claimedSize ?? node.activeRevision?.storageSize ?? null,
        creationTime: node.creationTime ? node.creationTime.toISOString() : null,
        modificationTime: node.modificationTime ? node.modificationTime.toISOString() : null,
        tags: tagNames(node.photo?.tags),
        mainPhotoNodeUid: node.photo?.mainPhotoNodeUid ?? null,
        relatedPhotoNodeUids: node.photo?.relatedPhotoNodeUids ?? [],
    };
}

/** SDK cache files the "clear cache" endpoint unlinks (WAL/SHM siblings too). */
export const CACHE_FILE_GLOB = /^cache-.*\.sqlite(-(shm|wal))?$/i;

/** Minimal shape of an unlink error — enough to classify ENOENT vs real failures. */
interface UnlinkErrorLike {
    code?: string;
}

/**
 * Unlink a batch of cache files, classifying each outcome. Only `ENOENT`
 * (already gone — e.g. a rotation in flight) counts as "removed"; any other
 * error (EACCES, EIO, …) lands in `failed` so the caller can report that the
 * clear was not actually complete instead of claiming a clean sweep.
 *
 * Pure function: `unlink` is injected so it can be unit-tested without
 * touching the filesystem. The bridge passes a closure over `Bun.file().unlink()`.
 */
export async function clearCacheFiles(
    names: string[],
    unlink: (name: string) => Promise<void>,
): Promise<{ removed: string[]; failed: string[] }> {
    const removed: string[] = [];
    const failed: string[] = [];
    for (const name of names) {
        try {
            await unlink(name);
            removed.push(name);
        } catch (err) {
            if ((err as UnlinkErrorLike)?.code === 'ENOENT') {
                removed.push(name);
            } else {
                failed.push(name);
            }
        }
    }
    return { removed, failed };
}

/**
 * Sweep stale work files from a directory. Removes any file matching
 * {@link STALE_WORK_FILE_GLOB} that is older than `maxAgeMs` milliseconds.
 * Returns the list of removed filenames.
 *
 * This is a pure function that takes a list of directory entries and a
 * current-time callback so it can be unit-tested without touching the
 * filesystem. The bridge calls it at startup to clean up orphaned temp
 * files left by a previous crash.
 */
export function sweepStaleWorkFiles(
    entries: Array<{ name: string; mtimeMs: number }>,
    nowMs: number,
    maxAgeMs: number,
): string[] {
    const cutoff = nowMs - maxAgeMs;
    const removed: string[] = [];
    for (const entry of entries) {
        if (STALE_WORK_FILE_GLOB.test(entry.name) && entry.mtimeMs < cutoff) {
            removed.push(entry.name);
        }
    }
    return removed;
}

/** Maximum number of uids accepted in a single /nodes or /thumbnails request. */
export const MAX_UID_BATCH = 5000;

/**
 * Parse a JSON request body, returning `null` when the body is not valid JSON
 * so callers can answer 400 instead of letting the parse error bubble up as a
 * 500. A `null`/empty body also yields `null` (callers already tolerate that).
 */
export async function parseJsonBody(request: Request): Promise<unknown | null> {
    try {
        return await request.json();
    } catch {
        return null;
    }
}

/**
 * Validate a Proton photo uid before it is used to build filesystem paths,
 * temp filenames, or response headers. Uids are opaque base64url-ish
 * identifiers; anything else (path separators, `..`, whitespace, control
 * chars, non-strings) is rejected so a request can never escape the work dir
 * or probe arbitrary files.
 */
export function isValidUid(uid: unknown): uid is string {
    return typeof uid === 'string' && /^[A-Za-z0-9_=~-]{1,512}$/.test(uid);
}

/**
 * Build a sanitized error response body for unexpected failures. Never echo
 * the underlying error text (SDK messages can reveal internal Proton API
 * URLs, filesystem paths, and library structure to callers); instead return a
 * generic message plus a short `ref` the operator can correlate with the
 * server-side log, which carries the full error.
 */
export function sanitizedErrorBody(ref: string): { ok: false; error: 'internal error'; ref: string } {
    return { ok: false, error: 'internal error', ref };
}

/** A successfully parsed byte range. */
export interface ParsedRange {
    start: number;
    end: number;
    length: number;
}

/** Result of parsing a Range header for a body of the given `size`. */
export interface RangeResult {
    status: number;
    /** Present only when the request is unsatisfiable (416). */
    contentRange?: string;
    /** Present only on a satisfiable 206 range request. */
    range?: ParsedRange;
}

/**
 * Parse a single `Range: bytes=start-end | start- | -suffix` header so the
 * browser can seek. Returns `null` for no header or an unsupported form (the
 * caller then serves the full body with status 200), matching common static
 * server behavior. A `start >= size` request yields `{status: 416}` with the
 * `Content-Range` header value the caller should return (bytes `*` slash size).
 */
export function parseRange(rangeHeader: string | null | undefined, size: number): RangeResult | null {
    if (!rangeHeader) return null;
    const m = /^bytes=(\d*)-(\d*)$/.exec(rangeHeader.trim());
    if (!m || (!m[1] && !m[2])) return null;
    let start = 0;
    let end = size - 1;
    if (m[1]) {
        start = parseInt(m[1], 10);
        if (m[2]) end = parseInt(m[2], 10);
    } else {
        start = Math.max(0, size - parseInt(m[2], 10));
    }
    if (start >= size) {
        return { status: 416, contentRange: `bytes */${size}` };
    }
    end = Math.min(end, size - 1);
    return { status: 206, range: { start, end, length: end - start + 1 } };
}

/** A timeout signal that can be cleared once the operation it guards settles. */
export interface TimeoutSignal {
    signal: AbortSignal;
    clear: () => void;
}

/**
 * Build an AbortSignal that fires after `timeoutMs`, or as soon as
 * `innerSignal` aborts (whichever comes first). Unlike `AbortSignal.timeout()`,
 * the underlying timer is referenceable and can be released via `clear()`, so
 * an operation that settles early (e.g. a fast download) does not keep a timer
 * pending for the full timeout duration.
 *
 * `clear()` is idempotent and safe to call more than once; it stops the timer
 * and detaches the inner-signal listener. Call it in a `finally` (or on the
 * cancel path) once the guarded operation has settled.
 */
export function withTimeoutSignal(innerSignal: AbortSignal, timeoutMs: number): TimeoutSignal {
    const controller = new AbortController();
    const onInnerAbort = () => controller.abort();
    if (innerSignal.aborted) {
        controller.abort();
    } else {
        innerSignal.addEventListener('abort', onInnerAbort, { once: true });
    }
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    return {
        signal: controller.signal,
        clear: () => {
            clearTimeout(timer);
            innerSignal.removeEventListener('abort', onInnerAbort);
        },
    };
}

/**
 * Classify a node's media type into one of three serving states (issue #66).
 * `mediaType` is null when the node metadata lookup failed or the node has no
 * media type — that is "unknown", not "image". Unknown files are served as
 * `application/octet-stream` and take the Range-capable temp-file path, so a
 * video whose metadata lookup failed still plays instead of silently falling
 * back to the image path (no Range, wrong `image/jpeg` Content-Type).
 */
export function classifyMediaType(mediaType: string | null): { kind: 'image' | 'video' | 'unknown'; contentType: string } {
    if (mediaType?.startsWith('video/')) {
        return { kind: 'video', contentType: mediaType };
    }
    if (mediaType?.startsWith('image/')) {
        return { kind: 'image', contentType: mediaType };
    }
    return { kind: 'unknown', contentType: 'application/octet-stream' };
}

/**
 * Build the status + headers for a HEAD response served from node metadata,
 * so the bridge never downloads a file just to answer a HEAD request (issue
 * #62). `size` is the node's claimed size when known; pass `null` for images,
 * which are streamed live without Content-Length on GET and so advertise no
 * length on HEAD either. A satisfiable `Range` header yields 206 with
 * `Content-Range`; an unsatisfiable one yields 416 — matching the GET path.
 */
export function headResponseHeaders(
    uid: string,
    contentType: string,
    size: number | null,
    rangeHeader: string | null | undefined,
): { status: number; headers: Record<string, string> } {
    const headers: Record<string, string> = {
        'Cache-Control': 'no-store',
        'X-Photo-Uid': uid,
        'Content-Type': contentType,
    };
    if (size === null) {
        return { status: 200, headers };
    }
    headers['Accept-Ranges'] = 'bytes';
    const parsed = parseRange(rangeHeader, size);
    if (parsed?.status === 416) {
        headers['Content-Range'] = parsed.contentRange ?? `bytes */${size}`;
        return { status: 416, headers };
    }
    if (parsed?.range) {
        headers['Content-Length'] = String(parsed.range.length);
        headers['Content-Range'] = `bytes ${parsed.range.start}-${parsed.range.end}/${size}`;
        return { status: 206, headers };
    }
    headers['Content-Length'] = String(size);
    return { status: 200, headers };
}

/**
 * True when a video's claimed size exceeds the operator's temp-file cap
 * (`PROTON_BRIDGE_MAX_VIDEO_TEMP_BYTES`). A cap of 0 (or unset) disables the
 * guard; an unknown size bypasses it (can't guard what we don't know).
 */
export function exceedsVideoTempCap(size: number | null, capBytes: number): boolean {
    return capBytes > 0 && size !== null && size > capBytes;
}

/**
 * `x-pm-appversion` sent with every Proton request. Proton's SDK guidelines
 * reserve `cli-drive@…` for its own CLI: a third-party client must identify
 * itself as `external-drive-{name}@{semver}-{channel}` or risk being blocked.
 * The SDK derives the sign-in client id from the same prefix.
 */
export const BRIDGE_APP_VERSION = 'external-drive-proton_faces@1.8.0-stable';

/** Minimal shape of an SDK DriveEvent — enough for `summarizeEvents`. */
export interface DriveEventLike {
    type: string;
    eventId: string;
    nodeUid?: string;
    isTrashed?: boolean;
}

export interface EventSummary {
    /** Cursor to pass as `since` next time. */
    eventId: string | null;
    /** The changes cannot be listed (cursor too old): run a full scan. */
    refresh: boolean;
    changed: string[];
    removed: string[];
}

/** Fold a run of volume events into the last known state of each node. */
export function summarizeEvents(events: DriveEventLike[], since: string | null): EventSummary {
    let eventId = since;
    let refresh = false;
    const last = new Map<string, 'changed' | 'removed'>();
    for (const event of events) {
        if (event.type === 'tree_remove') {
            refresh = true;
            continue; // its event id is the literal 'none', not a cursor
        }
        eventId = event.eventId;
        if (event.type === 'tree_refresh') {
            refresh = true;
        } else if (event.nodeUid) {
            last.set(event.nodeUid, event.type === 'node_deleted' || event.isTrashed ? 'removed' : 'changed');
        }
    }
    const pick = (state: string) => [...last].filter(([, s]) => s === state).map(([uid]) => uid);
    return { eventId, refresh, changed: pick('changed'), removed: pick('removed') };
}

/** Event cursors are opaque base64-ish ids; reject anything else before it reaches a URL. */
export function isValidEventId(value: string): boolean {
    return /^[A-Za-z0-9_=-]{1,256}$/.test(value);
}

export interface BackpressuredPipe {
    readable: ReadableStream<Uint8Array>;
    writable: WritableStream<Uint8Array>;
    /** End the readable side. Idempotent; a no-op once failed or cancelled. */
    finish(): void;
    /** Error the readable side. Idempotent; a no-op once finished or cancelled. */
    fail(err: unknown): void;
}

/**
 * A writable/readable pair where the writer is held back by the reader.
 *
 * `write()` resolves only once the reader has room again, so a producer that
 * awaits its writes (the SDK downloader does) runs at the speed of the HTTP
 * client instead of filling memory with the whole file. At most
 * `highWaterMark` chunks wait in the queue.
 *
 * When the reader cancels, `onCancel` runs once and every later write rejects,
 * which stops the producer.
 *
 * `signal` is the producer's deadline. A reader that stops reading without
 * disconnecting leaves a write parked for ever; when the signal aborts the
 * pipe fails, the parked write is released and later writes reject, so the
 * producer ends and frees whatever it holds (an SDK download slot).
 */
export function backpressuredPipe(onCancel?: () => void, highWaterMark = 2, signal?: AbortSignal): BackpressuredPipe {
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    let wake: (() => void) | null = null;
    let settled = false;
    const release = () => {
        const w = wake;
        wake = null;
        w?.();
    };
    const readable = new ReadableStream<Uint8Array>(
        {
            start(c) {
                controller = c;
            },
            pull() {
                release();
            },
            cancel() {
                settled = true;
                release();
                onCancel?.();
            },
        },
        { highWaterMark },
    );
    const finish = () => {
        if (settled) return;
        settled = true;
        controller.close();
    };
    const fail = (err: unknown) => {
        if (settled) return;
        settled = true;
        release();
        controller.error(err);
    };
    const writable = new WritableStream<Uint8Array>({
        write(chunk) {
            if (settled) throw new Error('stream closed by reader');
            controller.enqueue(chunk);
            if ((controller.desiredSize ?? 1) > 0) return;
            return new Promise<void>((resolve) => {
                wake = resolve;
            });
        },
        close: finish,
        abort: fail,
    });
    if (signal) {
        const onAbort = () => fail(new Error('stream deadline exceeded'));
        if (signal.aborted) onAbort();
        else signal.addEventListener('abort', onAbort, { once: true });
    }
    return { readable, writable, finish, fail };
}

/**
 * Re-expose `source` as a stream that reads one chunk per `pull()`, so nothing
 * is read ahead of the consumer. `onSettled` runs exactly once when the stream
 * ends, errors or is cancelled (used to delete the temp file behind it).
 */
export function pullThrough(
    source: ReadableStream<Uint8Array>,
    onSettled: () => void | Promise<void>,
): ReadableStream<Uint8Array> {
    const reader = source.getReader();
    let settled = false;
    const settle = async () => {
        if (settled) return;
        settled = true;
        await onSettled();
    };
    return new ReadableStream<Uint8Array>(
        {
            async pull(controller) {
                try {
                    const { done, value } = await reader.read();
                    if (done) {
                        await settle();
                        controller.close();
                    } else {
                        controller.enqueue(value);
                    }
                } catch (err) {
                    await settle();
                    controller.error(err);
                }
            },
            async cancel(reason) {
                try {
                    await reader.cancel(reason);
                } finally {
                    await settle();
                }
            },
        },
        { highWaterMark: 1 },
    );
}
