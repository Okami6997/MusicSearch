"use strict";

const test = require("node:test");
const assert = require("node:assert");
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
