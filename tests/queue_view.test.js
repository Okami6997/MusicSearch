"use strict";

const test = require("node:test");
const assert = require("node:assert");
const { section, load: loadApp } = require("./helpers");

function load() {
    const posts = [], handlers = {};
    const app = loadApp(["IN_LIBRARY", "renderQueue", "queueGroup", "queueRow", "patchQueue", "statusText", "playBtn", "PLAY_PATH", "window._sfRetryTask"], {
        queueData: [], queueModal: { classList: { contains: () => false } },
        socket: { on: (name, fn) => { handlers[name] = fn; } },
        refreshProviderHealth() {}, updateQueueBadge() {}, refreshQueue: async () => {},
        fetch: async (url, options) => { posts.push([url, options.method]); },
    });
    app.run(section('socket.on("download_progress"', "    // ── Search Filters Modal"));
    return {
        ...app, posts, progress: handlers.download_progress,
        row(task) {
            app.context.queueData = [{ id: "7", title: "t", ...task }];
            app.context.renderQueue();
            return app.$("#queue-list").innerHTML;
        },
    };
}

test("retry and stop buttons fit the status", () => {
    const app = load();
    const buttons = (task) => [/_sfRetryTask\('7'\)/, /_sfCancelTask\('7'\)/].map((b) => b.test(app.row(task)));
    for (const [status, retry_at, retry, stop] of [["failed", 0, true, false], ["failed", 1000, true, true],
        ["cancelled", undefined, true, false], ["downloading", undefined, false, true], ["completed", undefined, false, false]]) {
        assert.deepStrictEqual(buttons({ status, retry_at }), [retry, stop], `${status}, retry_at ${retry_at}`);
    }
});

test("a planned retry shows its time", () => {
    const app = load();
    const time = new Date(1000 * 1000).toLocaleTimeString();
    const html = app.row({ status: "failed", error: "Tidal: timeout; Amazon: HTTP 403", retry_at: 1000 });
    assert.ok(html.includes(`Failed, next try at ${time}`));
    assert.ok(html.includes(">Tidal: timeout</div>") && html.includes(">Amazon: HTTP 403</div>"));
    assert.ok(!app.row({ status: "failed", error: "x", retry_at: 0 }).includes("next try"));
});

test("only the last failure gives a message", () => {
    const app = load();
    app.progress({ id: "7", title: "t", status: "failed", error: "x", retry_at: 1000 });
    assert.deepStrictEqual(app.toasts, []);
    app.progress({ id: "7", title: "t", status: "failed", error: "x", retry_at: 0 });
    assert.strictEqual(app.toasts.length, 1);
});

test("the button calls the retry route", async () => {
    const app = load();
    await app.context.window._sfRetryTask("a/b");
    assert.deepStrictEqual(app.posts, [["/api/queue/retry/a%2Fb", "POST"]]);
});

test("the head line counts, and the list puts active downloads first", () => {
    const app = load();
    app.context.queueData = ["completed", "failed", "queued", "downloading", "resolving"]
        .map((status) => ({ id: status, title: status, status, output_path: "/a/b/song.opus" }));
    app.context.renderQueue();
    const list = app.$("#queue-list");
    assert.strictEqual(app.$("#queue-summary").textContent, "2 active, 1 waiting, 1 failed, 1 finished");
    assert.deepStrictEqual([...list.innerHTML.matchAll(/data-id="(\w+)"/g)].map((m) => m[1]),
        ["downloading", "resolving", "queued", "failed", "completed"]);
    assert.ok(list.innerHTML.includes('title="/a/b/song.opus">song.opus<'));
});

test("stop and clear are off when they have nothing to do", () => {
    const app = load();
    const states = (task) => { app.row(task); return ["#btn-stop-all-queue", "#btn-clear-queue"].map((id) => app.$(id).disabled); };
    for (const [task, disabled] of [[{ status: "downloading" }, [false, true]],
        [{ status: "completed" }, [true, false]], [{ status: "failed", retry_at: 1000 }, [false, true]]]) {
        assert.deepStrictEqual(states(task), disabled, task.status);
    }
});

test("a completed download shows its note as a short, escaped warning", () => {
    const app = load();
    const note = `MP3 conversion failed, kept the original file: <b>"x"\n${"y".repeat(500)}`;
    const html = app.row({ status: "completed", error: note });
    assert.ok(html.includes("Done") && !html.includes("Failed") && !html.includes("<b>"));
    const [, title, shown] = html.match(/class="queue-reason queue-warning" title="([^"]*)">([^<]*)</);
    assert.ok(title.endsWith("y".repeat(500)));
    assert.ok(shown.endsWith("...") && !shown.includes("\n") && !shown.includes("y".repeat(120)));
});

test("a song of the library is no new download and no warning", () => {
    const app = load();
    const task = { id: "7", title: "t", status: "completed", error: "Already in your library", source: "" };
    const html = app.row(task);
    assert.ok(html.includes("Already in your library") && !html.includes("Done") && !html.includes("queue-warning"));
    app.progress(task);
    assert.deepStrictEqual(app.toasts, ['"t" is already in your library']);
});
