"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const { extract, section, fakeElement, load: loadApp } = require("./helpers");

const tick = () => new Promise((resolve) => setImmediate(resolve));
const error = (name) => Object.assign(new Error(name), { name });

// Behaves as <audio preload="none">: nothing loads, so no canplay, before play().
function fakePlayer() {
    let pending = null;
    const settle = (fn) => { const p = pending; pending = null; if (p) fn(p); };
    return {
        paused: true, src_: "", plays: 0,
        set src(url) {
            this.src_ = url;
            this.paused = true;
            settle((p) => p.reject(error("AbortError")));
        },
        get src() { return this.src_; },
        play() {
            this.plays++;
            this.paused = false;
            return new Promise((resolve, reject) => { pending = { resolve, reject }; });
        },
        pause() {
            this.paused = true;
            settle((p) => p.reject(error("AbortError")));
        },
        load() { if (this.oncanplay) this.oncanplay(); },
        // Settles play() now; its then() callback runs later.
        resolve() { settle((p) => p.resolve()); },
        async ready() {
            if (!pending) return;
            this.load();
            this.resolve();
            await tick();
        },
        async reject(name) {
            settle((p) => p.reject(error(name)));
            await tick();
        },
    };
}

function button() {
    const element = Object.assign(fakeElement(), { innerHTML: "<polygon/>" });
    Object.defineProperty(element, "state", { get() {
        const icon = this.innerHTML.includes("animateTransform") ? "spinner"
            : this.innerHTML.includes("<rect") ? "pause"
                : this.innerHTML.includes("<polygon") ? "play" : "?";
        return [...["loading", "playing"].filter((c) => this.classList.contains(c)), icon].join(" ");
    } });
    return element;
}

function load() {
    const player = fakePlayer();
    const app = loadApp([], { document: { getElementById: () => player }, escJs: String, RESULT_PAGE_SIZE: 50 });
    // The real _stopPreview of the section replaces the default of the loader.
    app.run(section("// ── Preview Player", "function _watchSentinel") + extract("window.sfCloseDetailModal", "_resetResultRows"));
    return {
        player, toasts: app.toasts, click: (url, btn) => app.window.sfTogglePreview(url, btn),
        closeModal: () => app.window.sfCloseDetailModal(),
        resetRows: () => app.context._resetResultRows(),
    };
}

const IDLE = "play", LOADING = "loading spinner", PLAYING = "playing pause";

test("a click calls play() in the handler and the preview plays", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    assert.strictEqual(player.plays, 1);
    assert.strictEqual(player.src, "a");
    assert.strictEqual(a.state, LOADING);
    await player.ready();
    assert.strictEqual(a.state, PLAYING);
    assert.deepStrictEqual(toasts, []);
});

test("a click on the playing button stops it, and the next click plays again", async () => {
    const { player, click } = load();
    const a = button();
    click("a", a);
    await player.ready();
    click("a", a);
    assert.ok(player.paused);
    assert.strictEqual(a.state, IDLE);
    click("a", a);
    await player.ready();
    assert.strictEqual(a.state, PLAYING);
});

test("a click while loading cancels without a message", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    click("a", a);
    await tick();
    assert.strictEqual(player.plays, 1);
    assert.ok(player.paused);
    assert.strictEqual(a.state, IDLE);
    assert.deepStrictEqual(toasts, []);
});

test("another button stops and resets the first one", async () => {
    for (const loaded of [true, false]) {
        const { player, toasts, click } = load();
        const a = button(), b = button();
        click("a", a);
        if (loaded) await player.ready();
        click("b", b);
        await tick();
        assert.strictEqual(a.state, IDLE);
        assert.strictEqual(b.state, LOADING);
        await player.ready();
        assert.strictEqual(a.state, IDLE);
        assert.strictEqual(b.state, PLAYING);
        assert.deepStrictEqual(toasts, []);
    }
});

test("late events of an old preview do not change the new one", async () => {
    const { player, toasts, click } = load();
    const a = button(), b = button();
    click("a", a);
    await player.ready();
    const { onerror, onended } = player;
    click("b", b);
    await player.ready();
    if (onerror) onerror();
    if (onended) onended();
    assert.strictEqual(b.state, PLAYING);
    click("b", b);
    assert.strictEqual(b.state, IDLE);
    assert.deepStrictEqual(toasts, []);
});

test("the rejected play() of a cancelled click does not reset the retry", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    click("a", a);
    click("a", a);
    await tick();
    assert.strictEqual(a.state, LOADING);
    await player.ready();
    assert.strictEqual(a.state, PLAYING);
    assert.deepStrictEqual(toasts, []);
});

test("an AbortError from an outside pause resets without a message", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    await player.reject("AbortError");
    assert.strictEqual(a.state, IDLE);
    assert.deepStrictEqual(toasts, []);
});

test("a failure shows one message and resets, in either event order", async () => {
    for (const errorFirst of [true, false]) {
        const { player, toasts, click } = load();
        const a = button();
        click("a", a);
        player.load();
        if (errorFirst && player.onerror) player.onerror();
        await player.reject("NotSupportedError");
        if (!errorFirst && player.onerror) player.onerror();
        await tick();
        assert.strictEqual(a.state, IDLE);
        assert.strictEqual(toasts.length, 1, `errorFirst=${errorFirst}: ${toasts}`);
    }
});

test("the button returns to its first state at the end", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    await player.ready();
    assert.strictEqual(a.state, PLAYING);
    player.paused = true;
    player.onended();
    assert.strictEqual(a.state, IDLE);
    assert.deepStrictEqual(toasts, []);
});

test("closing the album dialog or clearing the result list stops a preview", async () => {
    for (const [loaded, method] of [[true, "closeModal"], [false, "closeModal"], [true, "resetRows"], [false, "resetRows"]]) {
        const { player, toasts, click, [method]: closeModal } = load();
        const a = button();
        closeModal();
        click("a", a);
        if (loaded) await player.ready();
        closeModal();
        await player.ready();
        assert.ok(player.paused, `loaded=${loaded}`);
        assert.strictEqual(a.state, IDLE);
        assert.deepStrictEqual(toasts, []);
    }
});

test("an error after playback started shows one message and resets", async () => {
    const { player, toasts, click } = load();
    const a = button();
    click("a", a);
    await player.ready();
    if (player.onerror) player.onerror();
    assert.strictEqual(a.state, IDLE);
    assert.strictEqual(toasts.length, 1);
});

test("an old play() that resolves after a switch does not mark its button", async () => {
    const { player, click } = load();
    const a = button(), b = button();
    click("a", a);
    player.resolve();
    click("b", b);
    await tick();
    assert.strictEqual(a.state, IDLE);
    assert.strictEqual(b.state, LOADING);
});

test("the button uses the row's preview, else our route, and is grey without data", () => {
    const app = loadApp(["previewBtn", "_previewUrl"], { _noPreview: new Set() });
    const address = (t) => (app.context.previewBtn(t).match(/sfTogglePreview\('([^']*)'/) || [])[1];
    const t = { title: "A & B #1?", artist: "C", duration_ms: 1000 };
    assert.strictEqual(address({ ...t, preview_url: "https://x.test/a" }), "https://x.test/a");
    const query = new URLSearchParams(app.context._previewUrl({ ...t, url: "https://youtu.be/x" }).split("?")[1]);
    assert.deepStrictEqual(Object.fromEntries(query), { title: t.title, artist: "C", duration_ms: "1000" });
    assert.match(address(t), /^\/api\/song-preview\?/);
    const grey = (row) => {
        const html = app.context.previewBtn(row);
        return html.includes('aria-disabled="true"') && html.includes("No preview for") && !html.includes("onclick");
    };
    for (const bad of [{ title: "A", artist: "C" }, { ...t, artist: "" }, { ...t, title: "" },
        { ...t, duration_ms: 0, isrc: "USQX91300108" }]) assert.ok(grey(bad));
    assert.match(address({ url: "https://open.spotify.com/track/69kOkLUCkxIZYexIgSG8rq" }), /url=https/);
    app.context._noPreview.add(app.context._previewUrl(t));
    assert.ok(grey(t), "a row that is drawn again stays grey");
});

test("only a 404 makes the button grey", async () => {
    for (const status of [404, 400, 503, 0]) {
        const player = fakePlayer();
        const app = loadApp([], {
            document: { getElementById: () => player },
            fetch: async () => { if (!status) throw new Error("offline"); return { status }; },
        });
        app.run(section("// ── Preview Player", "function _watchSentinel"));
        const attributes = { "aria-label": "Preview Song" };
        const btn = Object.assign(button(), {
            getAttribute: (name) => attributes[name],
            setAttribute: (name, value) => { attributes[name] = value; },
        });
        app.window.sfTogglePreview("/api/song-preview?title=Song", btn);
        await player.reject("NotSupportedError");
        await tick();
        assert.strictEqual(attributes["aria-disabled"], [404, 400].includes(status) ? "true" : undefined, `status ${status}`);
        assert.strictEqual(app.toasts.length, 1);
        app.window.sfTogglePreview("/api/song-preview?title=Song", btn);
        assert.strictEqual(player.plays, [404, 400].includes(status) ? 1 : 2);
    }
});

test("the style of the page loader does not change the size of a loading button", () => {
    const css = fs.readFileSync(path.join(__dirname, "../static/css/style.css"), "utf8");
    // The button has the class "loading" too.
    assert.doesNotMatch(css, /(^|[,}\s])\.loading\b[^{}]*\{[^}]*padding/m);
});
