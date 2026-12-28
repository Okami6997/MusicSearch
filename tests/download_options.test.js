"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (...parts) => fs.readFileSync(path.join(__dirname, "..", ...parts), "utf8");
const SOURCE = read("static", "js", "app.js");
const HTML = read("templates", "index.html");
const BLOCK = SOURCE.match(/^    \/\/ ── Download options ─[\s\S]*?(?=^    window\.sfOpenDetailModal)/m)[0];
const DIALOG = HTML.match(/<div id="options-modal"[\s\S]*?<!-- Confirm dialog/)[0];
const CHECKS = ["resample", "lyrics", "cover", "details"];

// The selects and checkboxes as the markup declares them.
function element(id) {
    const select = DIALOG.match(new RegExp(`<select id="${id}"[\\s\\S]*?</select>`));
    const el = { value: "", checked: false, textContent: "", listeners: {},
        addEventListener(type, fn) { this.listeners[type] = fn; } };
    if (select) {
        el.options = [...select[0].matchAll(/<option value="([^"]*)">([^<]*)</g)]
            .map(([, value, text]) => ({ value, text }));
        el.value = el.options[0].value;
        Object.defineProperty(el, "selectedIndex",
            { get: () => el.options.findIndex((o) => o.value === el.value) });
    }
    return el;
}

function dialog(settings = { quality: "LOSSLESS", auto_resample: true, embed_lyrics: true }) {
    const elements = new Map();
    const $ = (s) => {
        if (!elements.has(s)) elements.set(s, element(s.slice(1)));
        return elements.get(s);
    };
    const state = { open: false, toasts: [], settings };
    const context = vm.createContext({
        $, window: {},
        fetch: async () => ({ ok: !!state.settings, json: async () => state.settings }),
        openDialog() { state.open = true; },
        closeDialog() { state.open = false; },
        toast: (message) => state.toasts.push(message),
    });
    vm.runInContext(BLOCK, context);
    const started = [];
    return {
        $, state, started,
        open: (source, title = "Get Lucky") =>
            context.window.sfWithOptions(title, (options) => started.push(options), source),
        choose(name, value) {
            $(`#option-${name}`)[CHECKS.includes(name) ? "checked" : "value"] = value;
            $("#options-modal").listeners.change();
        },
        download: () => $("#options-download").onclick(),
        summary: () => $("#options-summary").textContent,
    };
}

const plain = (value) => JSON.parse(JSON.stringify(value));
const DEFAULTS = { source: "", quality: "LOSSLESS", format: "original",
    resample: true, lyrics: true, cover: true, details: true };

test("the dialog opens with the settings and Download passes them on", async () => {
    const view = dialog({ quality: "HI_RES", auto_resample: false, embed_lyrics: false });
    await view.open();
    assert.strictEqual(view.state.open, true);
    assert.strictEqual(view.$("#options-subject").textContent, "Get Lucky");
    view.download();
    assert.strictEqual(view.state.open, false);
    assert.deepStrictEqual(plain(view.started),
        [{ ...DEFAULTS, quality: "HI_RES", resample: false, lyrics: false }]);
});

test("the last choice is remembered, Reset goes back to the settings, Cancel stores nothing", async () => {
    const view = dialog();
    await view.open();
    view.choose("format", "mp3");
    view.download();
    await view.open();
    assert.strictEqual(view.$("#option-format").value, "mp3");
    view.choose("lyrics", false);
    view.$("#options-cancel").listeners.click();
    assert.strictEqual(view.state.open, false);
    await view.open();
    assert.strictEqual(view.$("#option-lyrics").checked, true);
    await view.$("#options-reset").listeners.click();
    assert.strictEqual(view.$("#option-format").value, "original");
    assert.strictEqual(view.started.length, 1);
});

test("a source of the caller opens the dialog and is not remembered", async () => {
    const view = dialog();
    await view.open();
    view.choose("source", "qobuz");
    view.download();
    for (const source of ["tidal", ""]) {
        await view.open(source);
        assert.strictEqual(view.$("#option-source").value, source);
        view.download();
        assert.strictEqual(view.started.at(-1).source, source);
        await view.open();
        assert.strictEqual(view.$("#option-source").value, "qobuz");
    }
});

test("Escape closes only the top dialog, Enter starts its enabled main button", () => {
    const listeners = {};
    const context = vm.createContext({
        document: { body: { style: {} }, activeElement: null,
            addEventListener: (type, fn) => { listeners[type] = fn; } },
    });
    vm.runInContext(SOURCE.match(/^    \/\/ ── Dialogs ─[\s\S]*?(?=^    \/\*\* Ask before)/m)[0], context);
    const clicked = [];
    const modals = ["below", "top"].map((name) => {
        const modal = { name, style: {}, enabled: true, classList: { add() {}, remove() {} },
            contains: () => true, querySelectorAll: () => [] };
        modal.querySelector = (selector) => {
            if (selector === "[data-autofocus]") return null;
            if (selector === "[data-close]") return { click: () => { clicked.push(`close ${name}`); context.closeDialog(modal); } };
            return modal.enabled ? { click: () => clicked.push(`main ${name}`) } : null;
        };
        context.openDialog(modal);
        return modal;
    });
    const key = (name, tag = "input") => listeners.keydown(
        { key: name, preventDefault() {}, target: { matches: (s) => s === tag } });
    key("Enter");
    key("Enter", "select");
    key("Enter", "button");
    modals[1].enabled = false;
    key("Enter");
    key("Escape");
    key("Enter");
    assert.deepStrictEqual(clicked, ["main top", "close top", "main below"]);
});

test("the summary is in words", async () => {
    const view = dialog();
    await view.open();
    assert.strictEqual(view.summary(),
        "Original format, automatic source, FLAC files at 192 kHz, with lyrics, cover art and details");
    view.choose("format", "mp3");
    view.choose("source", "youtube");
    view.choose("cover", false);
    view.choose("details", false);
    assert.strictEqual(view.summary(), "MP3, from YouTube Music, with lyrics");
    assert.strictEqual(view.$("#option-resample").disabled, true);
    view.choose("lyrics", false);
    assert.strictEqual(view.summary(), "MP3, from YouTube Music, without new tags");
});

test("without the settings the dialog does not open", async () => {
    const view = dialog(null);
    await view.open();
    assert.strictEqual(view.state.open, false);
    assert.strictEqual(view.state.toasts.length, 1);
});

test("the dialog offers the values that the server accepts", () => {
    const server = read("backend", "downloader.py").match(/OPTION_VALUES = \{[\s\S]*?\n\}/)[0];
    for (const name of ["source", "quality", "format"]) {
        const allowed = [...server.match(new RegExp(`"${name}": \\(([^)]*)\\)`))[1].matchAll(/"([^"]*)"/g)]
            .map((m) => m[1]);
        assert.deepStrictEqual(element(`option-${name}`).options.map((o) => o.value).sort(), allowed.sort(), name);
    }
});

test("each download function sends the options", async () => {
    const take = (re) => SOURCE.match(re)[0];
    const sent = [];
    const context = vm.createContext({
        window: { _albumTracksCache: [{}], _playlistTracksCache: [{}] },
        fetch: async (url, init) => { sent.push([url, JSON.parse(init.body).options]); return { json: async () => ({}) }; },
        toast() {}, updateQueueBadge() {},
        _resolvedTrackDownloadContext: { isrc: "i" },
    });
    for (const name of ["sfDownloadResolvedTrack", "sfDownload", "sfDownloadAlbum"]) {
        vm.runInContext(take(new RegExp(`^    window\\.${name} = [\\s\\S]*?^    \\};$`, "m")), context);
    }
    for (const name of ["_sfDownloadAlbumTracks", "_sfDownloadPlaylistTracks"]) {
        vm.runInContext(take(new RegExp(`^        window\\.${name} = [\\s\\S]*?^        \\};$`, "m")), context);
    }
    const o = { format: "mp3" };
    const w = context.window;
    w.sfDownload("u", "", "t", "a", "", "", 0, 0, 0, 0, "", "", o);
    w.sfDownloadAlbum("1", "deezer", "", "", "", o);
    w._sfDownloadAlbumTracks(o);
    w._sfDownloadPlaylistTracks(o);
    w.sfDownloadResolvedTrack(o);
    assert.deepStrictEqual(sent.map(([, options]) => options), Array(5).fill(o));
    w.sfDownload("u");
    assert.strictEqual(sent.at(-1)[1], undefined);
});
