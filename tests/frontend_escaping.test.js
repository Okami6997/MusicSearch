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

const HELPERS = ["esc", "escJs", "serviceBadge", "fmtDuration", "fmtSize", "previewBtn"];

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
        hideAll() {}, updateFileButtonStates() {}, _watchSentinel() {}, _unwatchSentinel() {},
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
    const { context } = load(["_renderTrackRow", "_renderArtistRow", "_renderAlbumRow"]);
    for (const s of TITLES) {
        const [preview, download] = clicks(context._renderTrackRow(track(s), "qobuz"));
        assert.deepStrictEqual(preview.args, [s]);
        assert.deepStrictEqual(download.args, downloadArgs(s));

        const [artist] = clicks(context._renderArtistRow({ id: s, source: s, name: s, image_url: s }, "qobuz"));
        assert.deepStrictEqual(artist.args, ["artist", s, s, s, "", s]);

        const [view, get] = clicks(context._renderAlbumRow(album(s), "qobuz"));
        assert.deepStrictEqual(view.args, ["album", s, s, s, s, s]);
        assert.deepStrictEqual(get.args, [s, s, s, s, s]);
    }
});

test("numeric album and artist ids still work", () => {
    const { context } = load(["_renderArtistRow", "_renderAlbumRow"]);
    assert.strictEqual(clicks(context._renderArtistRow({ id: 7, name: "a" }, "qobuz"))[0].args[1], "7");
    assert.strictEqual(clicks(context._renderAlbumRow({ id: 8, title: "a" }, "qobuz"))[1].args[0], "8");
});

test("detail modal rows pass values to their handlers unchanged", () => {
    const { context } = load(["renderExpandItems"]);
    for (const s of TITLES) {
        const [download] = clicks(context.renderExpandItems("album", [track(s)], "qobuz"));
        assert.deepStrictEqual(download.args, downloadArgs(s));
        const [view, get] = clicks(context.renderExpandItems("artist", [album(s)], "qobuz"));
        assert.deepStrictEqual(view.args, ["album", s, s, s, s, s]);
        assert.deepStrictEqual(get.args, [s, s, s, s, s]);
    }
});

test("resolved album, playlist and URL views pass values to their handlers unchanged", () => {
    const app = load(["renderAlbumResults", "renderPlaylistResults", "renderResolveResults"]);
    const actions = () => app.$("#resolve-actions").innerHTML;
    for (const s of TITLES) {
        for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
            app.context[render]("u", { tracks: [track(s)] }, {});
            assert.deepStrictEqual(clicks(actions())[1].args, downloadArgs(s), render);
        }
        app.context.renderResolveResults(s, { parsed: { type: "playlist", platform: "spotify" } });
        assert.deepStrictEqual(clicks(actions())[0].args, [s, "spotify"]);
        app.context.renderResolveResults("u", { parsed: { type: "album", id: s, platform: s }, album: s, artist: s });
        assert.deepStrictEqual(clicks(actions())[0].args, [s, s || "qobuz", s, s, ""]);
    }
});

test("file, queue and schedule handlers receive values unchanged", () => {
    const app = load(["renderFileRow", "renderFileMetaSummary", "renderQueue", "statusText", "renderResampleSchedules"]);
    for (const s of TITLES) {
        assert.deepStrictEqual(clicks(app.context.renderFileRow({ path: s, name: s, size: 1 }, 0))[0].args, [s]);

        app.context.queueData = [{ id: s, status: "queued", title: s }];
        app.context.renderQueue();
        assert.deepStrictEqual(clicks(app.$("#queue-list").innerHTML)[0].args, [s]);

        app.context.scheduledResampleJobs = [{ id: s, name: s }];
        app.context.renderResampleSchedules();
        assert.deepStrictEqual(clicks(app.$("#resample-schedules").innerHTML)[0].args, [s]);
    }
});

test("unquoted numeric handler arguments are always numbers", () => {
    const app = load(["_renderTrackRow", "renderExpandItems", "renderAlbumResults", "renderPlaylistResults"]);
    const evil = "0);pwn();//";
    const bad = { ...track("t"), preview_url: "", duration_ms: evil, track_number: {}, total_tracks: "12", disc_number: null };
    const expected = [0, 0, 12, 0];
    const check = (html, index) => assert.deepStrictEqual(clicks(html)[index].args.slice(6, 10), expected);
    check(app.context._renderTrackRow(bad, "qobuz"), 0);
    check(app.context.renderExpandItems("album", [bad], "qobuz"), 0);
    for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
        app.context[render]("u", { tracks: [bad] }, {});
        check(app.$("#resolve-actions").innerHTML, 1);
    }
});

const EVIL = '"><img src=x onerror=pwn()>';
const clean = (html, where) => {
    assert.ok(html.length > 0, `${where} rendered nothing`);
    assert.ok(!html.includes("<img src=x"), `${where} did not escape a value: ${html}`);
};

test("synchronous renderers escape every field", () => {
    const app = load(["_renderTrackRow", "_renderArtistRow", "_renderAlbumRow", "renderExpandItems",
        "renderFileRow", "renderFileMetaSummary", "renderAnalysisResults", "renderResampleSchedules",
        "renderQueue", "statusText", "renderProviderHealth", "formatRetryAfter"]);
    const c = app.context;
    const all = (keys) => Object.fromEntries(keys.split(" ").map((k) => [k, EVIL]));
    const t = all("url isrc title artist album cover_url year duration_ms track_number total_tracks disc_number preview_url service sample_rate bit_depth hires");
    clean(c._renderTrackRow(t, "qobuz"), "track row");
    clean(c._renderArtistRow(all("id source name image_url albums_count service"), "qobuz"), "artist row");
    const al = all("id source title artist cover_url tracks_count release_date service");
    clean(c._renderAlbumRow(al, "qobuz"), "album row");
    clean(c.renderExpandItems("album", [t], "qobuz"), "album detail");
    clean(c.renderExpandItems("artist", [al], "qobuz"), "artist detail");
    clean(c.renderFileRow({ path: EVIL, name: EVIL, size: 1, metadata: all("artist title album year"), matched_fields: [EVIL] }, 0), "file row");

    c.renderAnalysisResults([
        { file_path: EVIL, error: EVIL },
        { ...all("file_name codec sample_rate bit_depth channels duration"), file_size: 1 },
    ]);
    clean(app.$("#analysis-results").innerHTML, "analysis table");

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

test("link views and analysis lists escape every field", () => {
    const app = load(["renderAlbumResults", "renderPlaylistResults", "renderResolveResults",
        "renderAnalysisFiles", "appendAnalysisFiles"], { analysisState: { hasMore: false } });
    const c = app.context;
    const html = (selector) => app.$(selector).innerHTML;
    const evilTrack = track(EVIL);

    for (const render of ["renderAlbumResults", "renderPlaylistResults"]) {
        c[render]("u", { tracks: [evilTrack], platform: EVIL }, {});
        clean(html("#resolve-actions"), render);
    }

    const keys = "isrc title artist album metadata_error tidal_url spotify_url amazon_url deezer_url youtube_url soundcloud_url apple_url";
    c.renderResolveResults("u", Object.fromEntries(keys.split(" ").map((k) => [k, EVIL])));
    clean(html("#platform-list"), "platform list");
    clean(html("#resolve-actions"), "resolved track");

    c.renderAnalysisFiles([{ name: EVIL, size: 1 }]);
    clean(html("#analysis-files"), "analysis list");
    app.$("#analysis-files").innerHTML = "";
    c.appendAnalysisFiles([{ name: EVIL, size: 1 }], 0);
    clean(html("#analysis-files"), "analysis list, next page");
});

test("detail modal escapes the error text", async () => {
    const app = load(["sfOpenDetailModal"], {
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
    const app = load(["sfShowFileMeta", "previewRename", "loadResampleFiles", "loadMoreResampleFiles", "loadHistory"], {
        fetch: async (url) => ({ json: async () => replies[url.split("?")[0]] }),
        getSelectedFiles: () => ["f"],
        resampleState: { path: "p", offset: 0, loading: false, hasMore: false },
        resampleFiles: [],
    });
    app.$("#resample-dir").value = "d";
    await app.run("window.sfShowFileMeta('p')");
    clean(app.$("#file-detail").innerHTML, "file detail");
    await app.context.previewRename();
    clean(app.$("#rename-preview").innerHTML, "rename preview");
    await app.context.loadResampleFiles();
    clean(app.$("#resample-files").innerHTML, "resample list");
    app.$("#resample-files").innerHTML = "";
    await app.context.loadMoreResampleFiles();
    clean(app.$("#resample-files").innerHTML, "resample list, next page");
    await app.context.loadHistory();
    clean(app.$("#history-list").innerHTML, "history");
});
