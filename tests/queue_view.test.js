"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");

function extract(pattern) {
    const match = SOURCE.match(new RegExp(`^    ${pattern}[^\\n]*\\n[\\s\\S]*?^    \\}\\)?;?$`, "m"));
    return match ? match[0] : "";
}

function load() {
    const list = { innerHTML: "", classList: { toggle() {} } }, toasts = [], posts = [], handlers = {};
    const context = vm.createContext({
        $: () => list, window: {}, queueData: [], queueModal: { classList: { contains: () => false } },
        esc: String, escJs: String, jsNum: Number, encodeURIComponent,
        socket: { on: (name, fn) => { handlers[name] = fn; } },
        toast: (text) => toasts.push(text), refreshProviderHealth() {}, updateQueueBadge() {}, refreshQueue: async () => {},
        fetch: async (url, options) => { posts.push([url, options.method]); },
    });
    vm.runInContext(["function renderQueue\\(", "function queueGroup\\(", "function queueRow\\(", "function patchQueue\\(",
        "function statusText\\(", "window\\._sfRetryTask = ",
        "socket\\.on\\(\"download_progress\""].map(extract).join("\n"), context);
    return {
        context, toasts, posts, progress: handlers.download_progress,
        row(task) { context.queueData = [{ id: "7", title: "t", ...task }]; context.renderQueue(); return list.innerHTML; },
    };
}

test("retry and stop buttons fit the status", () => {
    const app = load();
    const buttons = (task) => [/_sfRetryTask\('7'\)/, /_sfCancelTask\('7'\)/].map((b) => b.test(app.row(task)));
    assert.deepStrictEqual(buttons({ status: "failed", retry_at: 0 }), [true, false]);
    assert.deepStrictEqual(buttons({ status: "failed", retry_at: 1000 }), [true, true]);
    assert.deepStrictEqual(buttons({ status: "cancelled" }), [true, false]);
    assert.deepStrictEqual(buttons({ status: "downloading" }), [false, true]);
    assert.deepStrictEqual(buttons({ status: "completed" }), [false, false]);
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
    const list = app.context.$("#queue-list");
    assert.strictEqual(list.textContent, "2 active, 1 waiting, 1 failed, 1 finished");
    assert.deepStrictEqual([...list.innerHTML.matchAll(/data-id="(\w+)"/g)].map((m) => m[1]),
        ["downloading", "resolving", "queued", "failed", "completed"]);
    assert.ok(list.innerHTML.includes('title="/a/b/song.opus">song.opus<'));
});

test("stop and clear are off when they have nothing to do", () => {
    const app = load();
    const button = app.context.$("#btn-stop-all-queue");
    // The stub gives one element for each selector, so read the value after each of the two writes.
    const seen = [];
    Object.defineProperty(button, "disabled", { set: (v) => seen.push(v) });
    const states = (task) => { seen.length = 0; app.row(task); return seen; };
    assert.deepStrictEqual(states({ status: "downloading" }), [false, true]);
    assert.deepStrictEqual(states({ status: "completed" }), [true, false]);
    assert.deepStrictEqual(states({ status: "failed", retry_at: 1000 }), [false, true]);
});

test("a completed download shows its note as a short, escaped warning", () => {
    const app = load();
    app.context.esc = (v) => String(v).replace(/</g, "&lt;").replace(/"/g, "&quot;");
    const note = `MP3 conversion failed, kept the original file: <b>"x"\n${"y".repeat(500)}`;
    const html = app.row({ status: "completed", error: note });
    assert.ok(html.includes("Done") && !html.includes("Failed") && !html.includes("<b>"));
    const [, title, shown] = html.match(/class="queue-reason queue-warning" title="([^"]*)">([^<]*)</);
    assert.ok(title.endsWith("y".repeat(500)));
    assert.ok(shown.endsWith("...") && !shown.includes("\n") && !shown.includes("y".repeat(120)));
});
