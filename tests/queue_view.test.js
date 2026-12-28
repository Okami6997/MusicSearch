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
    const list = { innerHTML: "" }, toasts = [], posts = [], handlers = {};
    const context = vm.createContext({
        $: () => list, window: {}, queueData: [], queueModal: { classList: { contains: () => false } },
        esc: String, escJs: String, jsNum: Number, encodeURIComponent,
        socket: { on: (name, fn) => { handlers[name] = fn; } },
        toast: (text) => toasts.push(text), refreshProviderHealth() {}, updateQueueBadge() {}, refreshQueue: async () => {},
        fetch: async (url, options) => { posts.push([url, options.method]); },
    });
    vm.runInContext(["function renderQueue\\(", "function statusText\\(", "window\\._sfRetryTask = ",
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
    assert.ok(app.row({ status: "failed", error: "Tidal: timeout", retry_at: 1000 })
        .includes(`Failed: Tidal: timeout (next try at ${time})`));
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
