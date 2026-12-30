"use strict";

const test = require("node:test");
const assert = require("node:assert");
const { extract, section, fakeElement, fakeDom, fakeDocument, load: loadApp } = require("./helpers");

const tick = () => new Promise((resolve) => setImmediate(resolve));

// An <audio> element as far as the player uses it. `event` acts as the browser does.
function fakeAudio() {
    return Object.assign(fakeElement(), {
        paused: true, currentTime: 0, duration: NaN, error: null, src: "", unsupported: [],
        focus() {},
        canPlayType(type) { return this.unsupported.includes(type) ? "" : "maybe"; },
        play() { this.paused = false; this.listeners.play(); return Promise.resolve(); },
        pause() { this.paused = true; },
        load() { this.error = null; },
        getAttribute() { return this.src || null; },
        removeAttribute() { this.src = ""; },
    });
}

function load(status = 404, fetch = async () => ({ status })) {
    const music = fakeAudio(), preview = fakeElement();
    const focused = [];
    const dom = fakeDom((selector) => ({ "#music-player": music, "#preview-player": preview })[selector]
        || Object.assign(fakeElement(), { focus: () => focused.push(selector) }));
    const state = { previewStops: 0 };
    const app = loadApp(["fileFormat", "fmtDuration"], {
        $: dom, navigator: {}, document: { ...fakeDocument(), documentElement: fakeElement() },
        fetch, setTimeout, _stopPreview() { state.previewStops++; },
        queueData: [], fileState: { files: { files: [] } },
    });
    app.run(section("// ── Music Player", "// ── Logo"));
    const playing = () => decodeURIComponent(music.src.split("path=")[1] || "");
    const click = (id) => dom(id).listeners.click();
    const fail = async (code) => { music.error = { code }; music.paused = true; await music.listeners.error(); await tick(); };
    const files = (...paths) => { app.context.fileState.files.files = paths.map((path) => ({ path, name: path })); };
    return { ...app, music, preview, state, playing, click, fail, files, focused };
}

test("the list starts at the file and goes on to the last one", () => {
    const { music, playing, click, window, files, $ } = load();
    files("/m/a.flac", "/m/b.mp3", "/m/c.m4a");
    window.sfPlayFile("/m/b.mp3");
    assert.deepStrictEqual([playing(), $("#player-play").title], ["/m/b.mp3", "Pause"]);
    click("#player-next");
    assert.strictEqual(playing(), "/m/c.m4a");
    assert.ok($("#player-next").disabled);
    music.listeners.ended();
    assert.strictEqual(playing(), "/m/c.m4a");
    music.currentTime = 10;
    music.duration = 100;
    click("#player-previous");
    assert.deepStrictEqual([music.currentTime, playing()], [0, "/m/c.m4a"]);
    click("#player-previous");
    assert.strictEqual(playing(), "/m/b.mp3");
    music.listeners.ended();
    assert.strictEqual(playing(), "/m/c.m4a");
});

test("a file that cannot play shows the reason, and the list goes on without a loop", async () => {
    const { music, toasts, playing, window, files, fail } = load();
    music.unsupported = ['audio/ogg; codecs="opus"'];
    files("/m/a.opus", "/m/b.flac", "/m/c.flac");
    window.sfPlayFile("/m/a.opus");
    assert.deepStrictEqual([toasts.pop(), playing()], ["This browser cannot play Opus files.", "/m/b.flac"]);
    music.listeners.playing();
    await fail(4);
    assert.deepStrictEqual([toasts.pop(), playing()], ["The file was not found in the download folder.", "/m/c.flac"]);
    await fail(4);
    assert.deepStrictEqual([toasts.length, playing()], [1, "/m/c.flac"]);
});

test("a lost server does not skip, a file in a wrong format does", async () => {
    for (const [status, code, next] of [[0, 2, "/m/a.flac"], [500, 4, "/m/a.flac"], [503, 4, "/m/a.flac"],
        [404, 4, "/m/a.flac"], [200, 4, "/m/b.flac"]]) {
        const { toasts, playing, window, files, fail } = load(status);
        files("/m/a.flac", "/m/b.flac");
        window.sfPlayFile("/m/a.flac");
        await fail(code);
        assert.deepStrictEqual([toasts.length, playing()], [1, next]);
    }
});

test("a new load or a close during the error check makes the check void", async () => {
    for (const action of ["#player-play", "#player-close"]) {
        let answer;
        const app = load(0, () => new Promise((resolve) => { answer = resolve; }));
        app.files("/m/a.flac", "/m/b.flac");
        app.window.sfPlayFile("/m/a.flac");
        app.music.listeners.playing();
        const check = app.fail(4);
        app.click(action);
        answer({ status: 404 });
        await check;
        assert.deepStrictEqual([app.toasts.length, app.playing()], [0, action === "#player-play" ? "/m/a.flac" : ""], action);
        if (action === "#player-close") assert.deepStrictEqual(app.focused, [".nav-tab.active"]);
    }
});

test("the time bar sets the position on release only", () => {
    const { music, window, files, $ } = load();
    files("/m/a.flac");
    window.sfPlayFile("/m/a.flac");
    music.duration = 100;
    $("#player-seek").value = "75";
    $("#player-seek").listeners.input();
    music.listeners.timeupdate();
    assert.deepStrictEqual([music.currentTime, $("#player-seek").value, $("#player-time").textContent], [0, "75", "1:15"]);
    $("#player-seek").listeners.change();
    assert.strictEqual(music.currentTime, 75);
});

test("an album plays each file one time, in the order of the numbers", () => {
    const { context, window, playing, click } = load();
    const item = (path) => ({ path, title: path });
    const items = [item("/m/10 - y.flac"), item("/m/2 - x.flac"), item("/m/10 - y.flac"), { title: "no file" }];
    assert.deepStrictEqual(Array.from(context.albumTracks(items), (t) => t.path), ["/m/2 - x.flac", "/m/10 - y.flac"]);
    context.items = items;
    require("node:vm").runInContext("_recent = [{ items }]", context);
    window.sfPlayRecent(0);
    assert.strictEqual(playing(), "/m/2 - x.flac");
    click("#player-next");
    assert.strictEqual(playing(), "/m/10 - y.flac");
});

test("only one of the two players plays", () => {
    const { music, preview, state, window, files } = load();
    files("/m/a.flac");
    window.sfPlayFile("/m/a.flac");
    assert.ok(state.previewStops > 0);
    preview.listeners.playing();
    assert.ok(music.paused);
});
