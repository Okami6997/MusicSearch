"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");

// Every function in the app.js IIFE starts and ends at an indent of four spaces.
function extract(name, optional) {
    const match = SOURCE.match(new RegExp(
        `^    (?:(?:async )?function ${name}\\(|window\\.${name} = (?:async )?function)[^\\n]*\\n[\\s\\S]*?^    \\};?$`, "m"));
    if (!match && !optional) assert.fail(`function "${name}" was not found in ${APP_JS}`);
    return match ? match[0] : "";
}

const HELPERS = ["esc", "escJs", "serviceBadge", "fmtDuration", "fmtSize", "previewBtn",
    "coverImg", "_plural", "_optionsBtn", "_trackButtons"];
const FILES = ["renderFileRow", "renderFileMetaSummary", "fileFormat", "emptyState"];
const QUEUE = ["renderQueue", "queueGroup", "queueRow", "patchQueue", "statusText"];
const FOLDERS = { files: { input: "#files-path", list: "#files-list" }, analysis: { input: "#analysis-path", list: "#analysis-files" }, resample: { input: "#resample-dir", list: "#resample-files" } };

function load(names, globals = {}) {
    const elements = new Map();
    const element = () => ({
        innerHTML: "", value: "", style: {}, dataset: {},
        classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
        insertAdjacentHTML(_, html) { this.innerHTML += html; },
        addEventListener() {}, querySelectorAll: () => [], remove() {},
    });
    const $ = (selector) => {
        if (!elements.has(selector)) elements.set(selector, element());
        return elements.get(selector);
    };
    const document = {
        body: { style: {} },
        createElement: () => ({
            set textContent(v) { this.text = v == null ? "" : String(v); },
            get innerHTML() {
                return this.text.replace(/&/g, "&amp;").replace(/</g, "&lt;")
                    .replace(/>/g, "&gt;").replace(/\u00a0/g, "&nbsp;");
            },
        }),
    };
    const context = vm.createContext({
        $, $$: () => [], document, window: {}, URL, URLSearchParams,
        toast(message) { throw new Error(`toast: ${message}`); },
        NO_COVER: "data:,", _stopPreview() {},
        hideAll() {}, updateFileButtonStates() {}, _watchSentinel() {}, _unwatchSentinel() {}, openDialog() {},
        ...globals,
    });
    const code = [
        ...HELPERS.map((n) => extract(n)),
        extract("escAttr", true), extract("jsNum", true),
        ...names.map((n) => extract(n)),
    ].join("\n");
    vm.runInContext(code, context);
    return { run: (expr) => vm.runInContext(expr, context), context, $ };
}

const ENTITIES = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'", "&nbsp;": "\u00a0" };
const decode = (s) => s.replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (e) => ENTITIES[e]);

// Run each inline onclick as a browser does and record the calls.
function clicks(html) {
    return [...html.matchAll(/ onclick="([^"]*)"/g)].map(([, raw]) => {
        const code = decode(raw);
        const calls = [];
        const window = new Proxy({}, { get: (_, fn) => (...args) => calls.push({ fn, args }) });
        let injected = false;
        const element = {};
        vm.runInNewContext(`(function () { ${code} }).call(element)`,
            { window, element, pwn: () => { injected = true; }, alert: () => { injected = true; } });
        assert.ok(!injected, `script injected through onclick: ${code}`);
        assert.strictEqual(calls.length, 1, `expected one call from onclick: ${code}`);
        return { fn: calls[0].fn, args: calls[0].args.filter((a) => a !== element) };
    });
}

const TITLES = [
    "Abbey Road",
    "Don't Look Back",
    'The "Best" Of',
    "<img src=x onerror=pwn()>",
    "AC\\DC \\n \\",
    "x\\');pwn();//",
    "x');pwn();//",
    "line one\nline two\r\nline three",
    "Tom &amp; Jerry &#39; &quot;",
    "a\u2028b\u2029c",
    "Кино 坂本龍一 أم كلثوم",
    "Party 🎉🔥",
];

const COLLECTION = ["renderAlbumResults", "renderPlaylistResults", "renderResolveResults",
    "_linkHead", "_renderCollection", "_collectionActions", "_renderAlbumTrackRow"];

// Run the callback of an options button, as sfWithOptions does after the user chose.
const OPTIONS = { quality: "x" };
function withOptions({ fn, args: [title, callback] }) {
    assert.strictEqual(fn, "sfWithOptions");
    const calls = [];
    const realm = callback.constructor("return this")();
    realm.window = new Proxy({}, { get: (_, name) => (...args) => calls.push({ fn: name, args: [...args] }) });
    callback(OPTIONS);
    return { title, ...calls[0] };
}

const track = (s) => ({
    url: s, isrc: s, title: s, artist: s, album: s, cover_url: s, year: s,
    duration_ms: 1000, track_number: 2, total_tracks: 3, disc_number: 1, preview_url: s,
});
const downloadArgs = (s) => [s, s, s, s, s, s, 1000, 2, 3, 1, s];
const album = (s) => ({ id: s, source: s, title: s, artist: s, cover_url: s });

test("escJs round trips through HTML parse then JS parse", () => {
    const { context } = load([]);
    for (const value of [...TITLES, "", "0", 0, 42, null, undefined]) {
        const [call] = clicks(`<b onclick="window.f('${context.escJs(value)}')">`);
        assert.deepStrictEqual(call.args, [String(value ?? "")], JSON.stringify(value));
    }
});

test("search result rows pass values to their handlers unchanged", () => {
    const app = load(["_renderTrackRow", "_renderArtistRow", "_renderAlbumRow", "renderRecent"]);
    const { context, $ } = app;
    for (const s of TITLES) {
        const [preview, download, options] = clicks(context._renderTrackRow(track(s), "qobuz"));
        assert.deepStrictEqual(preview.args, [s]);
        assert.deepStrictEqual(download.args, downloadArgs(s));
        assert.deepStrictEqual(withOptions(options), { title: s, fn: "sfDownload", args: [...downloadArgs(s), "", OPTIONS] });

        const [artist] = clicks(context._renderArtistRow({ id: s, source: s, name: s, image_url: s }, "qobuz"));
        assert.deepStrictEqual(artist.args, ["artist", s, s, s, "", s]);

        const [view, get, more] = clicks(context._renderAlbumRow(album(s), "qobuz"));
        assert.deepStrictEqual(view.args, ["album", s, s, s, s, s]);
        assert.deepStrictEqual(get.args, [s, s, s, s, s]);
        assert.deepStrictEqual(withOptions(more), { title: s, fn: "sfDownloadAlbum", args: [s, s, s, s, s, OPTIONS] });

        context.renderRecent([{ artist: s, album: s, title: s, cover_url: s }]);
        assert.deepStrictEqual(clicks($("#recent-list").innerHTML)[0].args, [s, s, s]);
    }
});

test("numeric album and artist ids still work", () => {
    const { context } = load(["_renderArtistRow", "_renderAlbumRow"]);
    assert.strictEqual(clicks(context._renderArtistRow({ id: 7, name: "a" }, "qobuz"))[0].args[1], "7");
    assert.strictEqual(clicks(context._renderAlbumRow({ id: 8, title: "a" }, "qobuz"))[1].args[0], "8");
});

test("detail modal rows pass values to their handlers unchanged", () => {
    const { context } = load(["renderExpandItems", "_renderAlbumTrackRow"]);
    for (const s of TITLES) {
        const [preview, download, options] = clicks(context.renderExpandItems("album", [track(s)], "qobuz"));
        assert.deepStrictEqual(preview.args, [s]);
        assert.deepStrictEqual(download.args, downloadArgs(s));
        assert.deepStrictEqual(withOptions(options).args, [...downloadArgs(s), "", OPTIONS]);
        const [view, get] = clicks(context.renderExpandItems("artist", [album(s)], "qobuz"));
        assert.deepStrictEqual(view.args, ["album", s, s, s, s, s]);
        assert.deepStrictEqual(get.args, [s, s, s, s, s]);
    }
});

test("resolved album and playlist views pass values to their handlers unchanged", () => {
    const app = load(COLLECTION);
    const actions = () => app.$("#resolve-results").innerHTML;
    for (const s of TITLES) {
        for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
            app.context[render]("u", { tracks: [track(s)] }, {});
            assert.deepStrictEqual(clicks(actions())[3].args, downloadArgs(s), render);
        }
    }
});

test("file, queue and schedule handlers receive values unchanged", () => {
    const app = load([...FILES, ...QUEUE, "renderResampleSchedules"]);
    for (const s of TITLES) {
        assert.deepStrictEqual(clicks(app.context.renderFileRow({ path: s, name: s, size: 1 }))[0].args, [s]);

        app.context.queueData = [{ id: s, status: "queued", title: s }];
        app.context.renderQueue();
        assert.deepStrictEqual(clicks(app.$("#queue-list").innerHTML)[0].args, [s]);

        app.context.scheduledResampleJobs = [{ id: s, name: s }];
        app.context.renderResampleSchedules();
        assert.deepStrictEqual(clicks(app.$("#resample-schedules").innerHTML)[0].args, [s]);
    }
});

test("unquoted numeric handler arguments are always numbers", () => {
    const app = load(["_renderTrackRow", "renderExpandItems", ...COLLECTION]);
    const evil = "0);pwn();//";
    const bad = { ...track("t"), preview_url: "", duration_ms: evil, track_number: {}, total_tracks: "12", disc_number: null };
    const expected = [0, 0, 12, 0];
    const check = (html, index) => assert.deepStrictEqual(clicks(html)[index].args.slice(6, 10), expected);
    check(app.context._renderTrackRow(bad, "qobuz"), 0);
    check(app.context.renderExpandItems("album", [bad], "qobuz"), 0);
    for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
        app.context[render]("u", { tracks: [bad] }, {});
        check(app.$("#resolve-results").innerHTML, 2);
    }
});

const EVIL = '"><img src=x onerror=pwn()>';
const clean = (html, where) => {
    assert.ok(html.length > 0, `${where} rendered nothing`);
    assert.ok(!html.includes("<img src=x"), `${where} did not escape a value: ${html}`);
};

test("synchronous renderers escape every field", () => {
    const app = load(["_renderTrackRow", "_renderArtistRow", "_renderAlbumRow", "renderExpandItems", "_renderAlbumTrackRow",
        ...FILES, "renderAnalysisResults", "resultTable", "renderResampleResults", "renderResampleSchedules",
        ...QUEUE, "renderProviderHealth", "formatRetryAfter", "jsNum", "renderRecent"]);
    const c = app.context;
    const all = (keys) => Object.fromEntries(keys.split(" ").map((k) => [k, EVIL]));
    const t = all("url isrc title artist album cover_url year duration_ms track_number total_tracks disc_number preview_url service sample_rate bit_depth hires");
    clean(c._renderTrackRow(t, "qobuz"), "track row");
    clean(c._renderArtistRow(all("id source name image_url albums_count service"), "qobuz"), "artist row");
    const al = all("id source title artist cover_url tracks_count release_date service");
    clean(c._renderAlbumRow(al, "qobuz"), "album row");
    c.renderRecent([t]);
    clean(app.$("#recent-list").innerHTML, "recent downloads");
    clean(c.renderExpandItems("album", [t], "qobuz"), "album detail");
    clean(c.renderExpandItems("artist", [al], "qobuz"), "artist detail");
    clean(c.renderFileRow({ path: EVIL, name: EVIL, size: 1, sample_rate: EVIL, metadata: all("artist title album year"), matched_fields: [EVIL] }), "file row");

    c.renderAnalysisResults([
        { file_path: EVIL, error: EVIL },
        { ...all("file_name codec sample_rate bits_per_sample channels duration file_size") },
    ]);
    clean(app.$("#analysis-results").innerHTML, "analysis table");

    c.renderResampleResults([
        { input_file: EVIL, success: true, original_deleted: true, delete_error: EVIL },
        { input_file: EVIL, skipped: true, skip_reason: EVIL },
        { input_file: EVIL, error: EVIL },
    ]);
    clean(app.$("#resample-result").innerHTML, "conversion results");

    c.scheduledResampleJobs = [{ ...all("id name status error"), files: { length: EVIL } }];
    c.renderResampleSchedules();
    clean(app.$("#resample-schedules").innerHTML, "schedules");

    const queue = () => { c.renderQueue(); clean(app.$("#queue-list").innerHTML, "queue"); };
    for (const status of ["downloading", "failed", "completed", EVIL]) {
        c.queueData = [{ id: EVIL, status, title: EVIL, cover_url: EVIL, error: EVIL, source: EVIL, output_path: EVIL, progress: EVIL }];
        queue();
    }

    c.renderProviderHealth([{ status: "cooldown", name: EVIL, last_error: EVIL, retry_after_seconds: EVIL }]);
    clean(app.$("#provider-health-list").innerHTML, "provider health");
});

test("link views and file lists escape every field", () => {
    const app = load([...COLLECTION,
        "showFiles", "updateSelection", "getSelectedFiles", ...FILES],
    { folders: FOLDERS, fileState: { analysis: { files: [] }, files: { files: [] } } });
    const c = app.context;
    const html = (selector) => app.$(selector).innerHTML;
    const evilTrack = track(EVIL);

    for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
        c[render]("u", { tracks: [evilTrack], platform: EVIL }, {});
        clean(html("#resolve-results"), render);
    }

    const keys = "isrc title artist album cover_url metadata_error tidal_url spotify_url amazon_url deezer_url youtube_url soundcloud_url apple_url";
    c.renderResolveResults("u", Object.fromEntries(keys.split(" ").map((k) => [k, EVIL])));
    clean(html("#resolve-results"), "resolved track");

    for (const page of ["files", "analysis"]) {
        c.showFiles(page, [{ path: EVIL, name: EVIL, size: 1 }]);
        clean(html(FOLDERS[page].list), "file list");
        app.$(FOLDERS[page].list).innerHTML = "";
        c.showFiles(page, [{ path: EVIL, name: EVIL, size: 1 }], { append: true });
        clean(html(FOLDERS[page].list), "file list, next page");
    }
});

test("detail modal escapes the error text", async () => {
    const app = load(["sfOpenDetailModal"], {
        _detailSeq: 0,
        fetch: async () => ({ json: async () => ({ error: EVIL }) }),
        toast() {},
    });
    await app.run("window.sfOpenDetailModal('album', '1', 'qobuz')");
    clean(app.$("#detail-modal-body").innerHTML, "detail modal error");
});

test("renderers that fetch escape every field", async () => {
    const all = (keys) => Object.fromEntries(keys.split(" ").map((k) => [k, EVIL]));
    const replies = {
        "/api/files/metadata": all("title artist album track_number disc_number year"),
        "/api/files/rename/preview": [all("old_name new_name"), all("old_name error")],
        "/api/files/audio": { files: [{ path: EVIL }], has_more: true },
        "/api/resample/info": [{ path: EVIL, sample_rate: EVIL, bits_per_sample: EVIL }],
        "/api/history/downloads": [all("cover_url title url artist source path quality format")],
        "/api/history/operations": [{ operation: EVIL, details: EVIL, files: "[]" }],
    };
    const app = load(["sfShowFileMeta", "previewRename", "loadFolder", "loadFolderPage", "addAudioInfo", "showFiles",
        ...FILES, "loadHistory", "historyFormat", "fmtDate"], {
        fetch: async (url) => ({ json: async () => replies[url.split("?")[0]] }),
        getSelectedFiles: () => ["f"], updateSelection() {},
        folders: FOLDERS, fileState: { resample: {} }, URLSearchParams,
    });
    app.$("#resample-dir").value = "d";
    await app.run("window.sfShowFileMeta('p')");
    clean(app.$("#file-detail").innerHTML, "file detail");
    await app.context.previewRename();
    clean(app.$("#rename-preview").innerHTML, "rename preview");
    await app.context.loadFolder("resample");
    clean(app.$("#resample-files").innerHTML, "resample list");
    app.$("#resample-files").innerHTML = "";
    await app.context.loadFolderPage("resample");
    clean(app.$("#resample-files").innerHTML, "resample list, next page");
    await app.context.loadHistory();
    clean(app.$("#history-list").innerHTML, "history");
});
