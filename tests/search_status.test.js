"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");

function extract(name) {
    const match = SOURCE.match(new RegExp(
        `^    (?:async )?function ${name}\\([^\\n]*\\n[\\s\\S]*?^    \\}$`, "m"));
    return match ? match[0] : "";
}

const FUNCTIONS = ["_isSectionEnabled", "_normalizeServiceKey", "_isServiceEnabled", "_applyServiceFiltersToTracks",
    "_applyServiceFiltersToItems", "_dedupeKey", "_mergeUnique", "_composeMergedTracks", "_rerenderSearchFromState",
    "doSearch", "_applyPartialResults", "_renderIncrementalSearchResults", "renderSearchResults",
    "_renderUnavailable", "showLoading", "showEmpty", "hideAll"];

const TASKS = ["qobuz_tracks", "qobuz_artists", "qobuz_albums", "youtube_tracks", "spotify_tracks", "amazon_tracks",
    "deezer_tracks", "deezer_albums", "soundcloud_tracks", "tidal_tracks", "itunes_tracks", "itunes_artists", "itunes_albums"];

// The failure values of classify_search_error in backend/search.py.
const FAILURES = ["degraded", "blocked", "rate_limited", "error"];
const statuses = (...failed) => Object.fromEntries(TASKS.map((task, i) => [task,
    { status: failed.includes(task) ? FAILURES[i % FAILURES.length] : "healthy", error: "", latency_ms: 1 }]));

function element() {
    const classes = new Set(["hidden"]);
    return {
        innerHTML: "", textContent: "",
        classList: {
            add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
            toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
        },
    };
}

function load() {
    const elements = new Map();
    const $ = (selector) => {
        if (!elements.has(selector)) elements.set(selector, element());
        return elements.get(selector);
    };
    let reply;
    const context = vm.createContext({
        $, window: { sfCloseSectionModal() {} }, loading: $("#loading"), empty: $("#empty"), searchFilters: null,
        socket: { on() {}, off() {} }, toast() {},
        fetch: async () => ({ json: async () => reply }),
        _getSearchQuery: () => "q", _getAdvancedParams: () => "", _unwatchSentinel() {},
        _renderArtistsSection: () => "artists", _renderAlbumsSection: () => "albums", _renderTracksSection: () => "tracks",
        _chevronSvg: "",
        _searchState: null, _latestSearchPayload: null, searchPagination: {},
        _searchFilters: { sections: { tracks: true, artists: true, albums: true }, services: {} },
    });
    vm.runInContext(FUNCTIONS.map(extract).join("\n"), context);
    return {
        context, $,
        search(data) { reply = data; return context.doSearch(); },
        // Same steps as the Apply button.
        filter(services) {
            context._searchFilters.services = services;
            if (context._latestSearchPayload) context._rerenderSearchFromState();
        },
        // The text the user sees, or "" when the line or its container is hidden.
        line() {
            const hidden = ["#search-results", "#search-unavailable"].some((s) => $(s).classList.contains("hidden"));
            return hidden ? "" : $("#search-unavailable").textContent;
        },
    };
}

const found = { tracks: [{ source: "qobuz", title: "t" }] };

test("failed services are named above the results", async () => {
    const app = load();
    await app.search({ ...found, source_status: statuses("amazon_tracks", "deezer_tracks", "deezer_albums") });
    assert.strictEqual(app.line(), "Not available: Deezer, Amazon Music");
});

test("all services use the names of the filter modal", async () => {
    const app = load();
    await app.search({ source_status: statuses(...TASKS) });
    const html = fs.readFileSync(path.join(__dirname, "..", "templates", "index.html"), "utf8");
    const names = [...html.matchAll(/data-filter-type="service"[^>]*>([^<]+)</g)].map((m) => m[1]);
    assert.strictEqual(names.length, 8);
    assert.strictEqual(app.line(), `Not available: ${names.join(", ")}`);
});

test("a service with one working task is not named", async () => {
    const app = load();
    await app.search({ ...found, source_status: statuses("qobuz_artists", "deezer_tracks", "itunes_tracks", "itunes_albums") });
    assert.strictEqual(app.line(), "");
});

test("the line is shown with no results", async () => {
    const app = load();
    await app.search({ source_status: statuses("tidal_tracks") });
    assert.match(app.$("#tracks-list").innerHTML, /No results found/);
    assert.strictEqual(app.line(), "Not available: Tidal");
});

test("the line follows the service filter without a new search", async () => {
    const app = load();
    await app.search({ ...found, source_status: statuses("tidal_tracks", "spotify_tracks") });
    app.filter({ tidal: false });
    assert.strictEqual(app.line(), "Not available: Spotify");
    app.filter({ tidal: false, spotify: false });
    assert.strictEqual(app.line(), "");
    app.filter({});
    assert.strictEqual(app.line(), "Not available: Tidal, Spotify");
});

test("a new search does not keep the line of the old one", async () => {
    for (const next of [found, { ...found, source_status: statuses() }, { error: "boom" }]) {
        const app = load();
        await app.search({ ...found, source_status: statuses("tidal_tracks") });
        assert.strictEqual(app.line(), "Not available: Tidal");
        const running = app.search(next);
        assert.strictEqual(app.line(), "");
        app.filter({});
        assert.strictEqual(app.line(), "", "Apply during the new search");
        app.context._applyPartialResults({ section: "tracks", data: found.tracks });
        assert.strictEqual(app.line(), "", "partial results of the new search");
        await running;
        app.filter({});
        assert.strictEqual(app.line(), "");
    }
    const app = load();
    await app.search({ ...found, source_status: statuses("tidal_tracks") });
    await app.search({ error: "boom" });
    app.filter({});
    assert.strictEqual(app.line(), "", "Apply after a failed search");
});
