import { describe, expect, test } from 'bun:test';
import { backpressuredPipe, pullThrough } from '../src/helpers';

const chunk = (n: number) => new Uint8Array([n]);
const tick = () => new Promise((resolve) => setTimeout(resolve, 5));

// The SDK downloader's calling pattern: getWriter, await each write,
// releaseLock on success (it never calls close).
async function produce(writable: WritableStream<Uint8Array>, total: number, written: { n: number }) {
    const writer = writable.getWriter();
    for (let i = 0; i < total; i++) {
        await writer.write(chunk(i));
        written.n = i + 1;
    }
    writer.releaseLock();
}

describe('backpressuredPipe', () => {
    test('a producer that awaits its writes cannot run ahead of the reader', async () => {
        const pipe = backpressuredPipe(undefined, 2);
        const written = { n: 0 };
        const done = produce(pipe.writable, 100, written).then(pipe.finish, pipe.fail);

        await tick();
        // Nobody reads: the producer is parked, not 100 chunks deep in memory.
        expect(written.n).toBeLessThanOrEqual(3);

        const reader = pipe.readable.getReader();
        const seen: number[] = [];
        for (;;) {
            const { done: end, value } = await reader.read();
            if (end) break;
            seen.push(value[0]);
            expect(written.n - seen.length).toBeLessThanOrEqual(3);
        }
        await done;
        expect(seen).toEqual(Array.from({ length: 100 }, (_, i) => i));
    });

    test('reader cancel runs onCancel once and stops the producer', async () => {
        let cancels = 0;
        const pipe = backpressuredPipe(() => cancels++, 1);
        const written = { n: 0 };
        const produced = produce(pipe.writable, 50, written);
        const reader = pipe.readable.getReader();
        await reader.read();
        await reader.cancel();
        await expect(produced).rejects.toThrow('stream closed by reader');
        expect(cancels).toBe(1);
        expect(written.n).toBeLessThan(50);
        // Late settle calls from the download's completion handler are no-ops.
        expect(() => { pipe.finish(); pipe.fail(new Error('late')); }).not.toThrow();
    });

    test('fail() errors the reader and releases a parked writer', async () => {
        const pipe = backpressuredPipe(undefined, 1);
        const writer = pipe.writable.getWriter();
        // Queue full after one chunk: this write stays pending until read or failed.
        const parked = writer.write(chunk(1));
        await tick();
        pipe.fail(new Error('upstream died'));
        await parked;
        const reader = pipe.readable.getReader();
        await expect(reader.read()).rejects.toThrow('upstream died');
    });
});

describe('backpressuredPipe deadline', () => {
    test('an expired deadline releases a writer parked behind a stalled reader', async () => {
        const deadline = new AbortController();
        const pipe = backpressuredPipe(undefined, 1, deadline.signal);
        const written = { n: 0 };
        // Nobody ever reads: without the deadline this producer never returns.
        const produced = produce(pipe.writable, 50, written);
        await tick();
        expect(written.n).toBe(0);
        deadline.abort();
        await expect(produced).rejects.toThrow('stream closed by reader');
        expect(written.n).toBeLessThan(50);
        await expect(pipe.readable.getReader().read()).rejects.toThrow('stream deadline exceeded');
    });

    test('a deadline already expired fails the pipe at once', async () => {
        const pipe = backpressuredPipe(undefined, 1, AbortSignal.abort());
        const writer = pipe.writable.getWriter();
        await expect(writer.write(chunk(1))).rejects.toThrow('stream closed by reader');
    });
});

describe('pullThrough', () => {
    function counted(total: number) {
        const state = { pulled: 0, cancelled: false };
        const source = new ReadableStream<Uint8Array>(
            {
                pull(controller) {
                    if (state.pulled === total) return controller.close();
                    controller.enqueue(chunk(state.pulled++));
                },
                cancel() {
                    state.cancelled = true;
                },
            },
            { highWaterMark: 0 },
        );
        return { source, state };
    }

    test('reads the source only as fast as it is consumed, then settles once', async () => {
        const { source, state } = counted(40);
        let settled = 0;
        const reader = pullThrough(source, () => { settled++; }).getReader();
        await tick();
        expect(state.pulled).toBeLessThanOrEqual(2);
        let n = 0;
        while (!(await reader.read()).done) {
            n++;
            expect(state.pulled - n).toBeLessThanOrEqual(2);
        }
        expect(n).toBe(40);
        expect(settled).toBe(1);
    });

    test('client disconnect cancels the source and still settles', async () => {
        const { source, state } = counted(40);
        let settled = 0;
        const reader = pullThrough(source, () => { settled++; }).getReader();
        await reader.read();
        await reader.cancel();
        expect(state.cancelled).toBe(true);
        expect(settled).toBe(1);
    });

    test('a source error settles and reaches the consumer', async () => {
        const source = new ReadableStream<Uint8Array>({
            pull() {
                throw new Error('disk gone');
            },
        });
        let settled = 0;
        const reader = pullThrough(source, () => { settled++; }).getReader();
        await expect(reader.read()).rejects.toThrow('disk gone');
        expect(settled).toBe(1);
    });
});
