"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");
const extract = (name) => SOURCE.match(new RegExp(
    `^    (?:async )?function ${name}\\([\\s\\S]*?^    \\}$`, "m"))[0];
const line = (start) => SOURCE.split("\n").find((l) => l.startsWith(`    ${start}`));

function element() {
    const classes = new Set();
    return {
        innerHTML: "", textContent: "", disabled: false,
        setAttribute() {}, insertAdjacentHTML(_, html) { this.innerHTML += html; },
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
    const state = { stops: 0, more: null };
    const context = vm.createContext({
        $, hideAll() {}, _renderUnavailable() {}, _isSectionEnabled: () => true,
        _applyServiceFiltersToItems: (items) => items,
        _stopPreview() { state.stops++; }, _watchSentinel: (_, fn) => { state.more = fn; }, _unwatchSentinel() { state.more = null; },
        _renderTrackRow: (t) => `[${t.title}]`, _renderArtistRow: (a) => `[${a.name}]`, _renderAlbumRow: (a) => `[${a.title}]`,
        RESULT_PAGE_SIZE: 50, RESULT_KINDS: ["tracks", "artists", "albums"], _resultTab: "tracks",
        _resultLimit: 50, _resultDrawn: 0, _searching: true, _latestSearchPayload: null,
    });
    vm.runInContext(["_dedupeKey", "_mergeUnique", "_applyPartialResults", "_visibleResults", "_resetResultRows",
        "_renderResults", "_plural", "_linkIn"].map(extract).join("\n") + "\n" + line("const _isLink"), context);
    const rows = () => ($("#tracks-list").innerHTML.match(/\[[^\]]*\]/g) || []).length;
    return { context, $, state, rows, send: (section, data) => context._applyPartialResults({ section, data }) };
}

const tracks = (from, count) => Array.from({ length: count }, (_, i) => ({ id: from + i, title: `t${from + i}` }));

test("a link is found in the text, other text is a search", () => {
    const { context } = load();
    const spotify = "https://open.spotify.com/track/1a?si=x";
    for (const [text, link] of [
        ["https://tidal.com/track/1", "https://tidal.com/track/1"], ["  HTTP://x.test/A", "http://x.test/A"], ["Youtu.be/aB", "https://youtu.be/aB"],
        ["spotify:track:abc", "spotify:track:abc"], [`Listen to this ${spotify}`, spotify], [`(${spotify}).`, spotify],
        [`https://t.co/x ${spotify} https://tidal.com/track/1`, spotify], ["open.spotify.com/track/1a?si=x", spotify], ["listen.tidal.com/album/2", "https://listen.tidal.com/album/2"],
        ["music.amazon.co.uk/albums/B0", "https://music.amazon.co.uk/albums/B0"], ["youtu.be/abc", "https://youtu.be/abc"],
        ["get lucky", ""], ["spotify", ""], ["Spotify: Sessions", ""], ["AC/DC", ""], ["Mr. Brightside", ""],
        ["Tidal.com", ""], ["nottidal.com/track/1", ""], ["http", ""], ["", ""],
    ]) {
        assert.strictEqual(context._linkIn(text), link, text);
        assert.strictEqual(vm.runInContext(`_isLink(${JSON.stringify(text)})`, context), !!link, text);
    }
});

test("the list grows at its end, 50 rows at first and more on scroll", () => {
    const app = load();
    app.send("tracks", tracks(0, 30));
    const first = app.$("#tracks-list").innerHTML;
    assert.strictEqual(app.rows(), 30);
    app.send("tracks", tracks(20, 80));
    assert.ok(app.$("#tracks-list").innerHTML.startsWith(first), "rows on screen do not move");
    assert.strictEqual(app.rows(), 50);
    assert.strictEqual(app.$("#result-count-tracks").textContent, 100);
    app.state.more();
    assert.strictEqual(app.rows(), 100);
    assert.strictEqual(app.state.more, null);
    assert.strictEqual(app.state.stops, 0, "a growing list does not stop the preview");
});

test("the Tracks tab stays while other results arrive first, then a tab with results is chosen", () => {
    const app = load();
    app.send("albums", [{ id: 1, title: "a" }]);
    assert.strictEqual(app.context._resultTab, "tracks");
    assert.match(app.$("#tracks-list").innerHTML, /Waiting for tracks/);
    assert.strictEqual(app.$("#result-tab-tracks").disabled, true);
    assert.strictEqual(app.$("#result-tab-albums").disabled, false);
    app.context._searching = false;
    app.context._renderResults();
    assert.strictEqual(app.context._resultTab, "albums");
    assert.strictEqual(app.$("#tracks-list").innerHTML, "[a]");
});

test("one result has no plural", () => {
    const { context } = load();
    assert.strictEqual(context._plural(1, "track"), "1 track");
    assert.strictEqual(context._plural("2", "track"), "2 tracks");
});

test("a link that fails shows the reason in the page, without a message", async () => {
    for (const [first, second] of [[{ error: "This link is not from a supported service." }],
        [{ parsed: { type: "playlist" } }, { error: "Could not open this Spotify playlist." }]]) {
        const replies = [first, second];
        const elements = new Map();
        const $ = (s) => elements.get(s) || elements.set(s, element()).get(s);
        const context = vm.createContext({
            $, searchInput: { value: "https://x.test" }, loading: element(), empty: element(), esc: String,
            _searchSeq: 0, _searching: false, _latestSearchPayload: null, _resetResultRows() {},
            showLoading() {}, hideAll() {}, toast() { assert.fail("a second message"); },
            fetch: async () => ({ json: async () => replies.shift() }),
        });
        vm.runInContext(["doResolve", "showFailure", "_linkIn"].map(extract).join("\n"), context);
        await context.doResolve();
        assert.ok($("#resolve-results").innerHTML.includes((second || first).error));
    }
});

test("a late album answer does not fill the dialog of a newer album", async () => {
    const elements = new Map();
    const $ = (s) => elements.get(s) || elements.set(s, element()).get(s);
    const answers = [];
    const context = vm.createContext({
        $, window: {}, URLSearchParams, NO_COVER: "", _detailSeq: 0, _stopPreview() {}, openDialog() {}, escJs: String,
        esc: String, toast() {}, _collectionActions: (items) => items[0], renderExpandItems: () => "",
        fetch: () => new Promise((resolve) => answers.push((name) => resolve({ json: async () => ({ items: [name] }) }))),
    });
    vm.runInContext(SOURCE.match(/^    window\.sfOpenDetailModal = [\s\S]*?^    \};$/m)[0], context);
    const a = context.window.sfOpenDetailModal("album", "1", "qobuz");
    const b = context.window.sfOpenDetailModal("album", "2", "qobuz");
    answers[1]("B");
    await b;
    answers[0]("A");
    await a;
    assert.strictEqual($("#detail-modal-body").innerHTML, "B");
});

test("recent downloads show each album one time, newest first, 12 at most", async () => {
    const elements = new Map();
    const $ = (s) => elements.get(s) || elements.set(s, element()).get(s);
    const context = vm.createContext({ $, esc: String, escJs: String, coverImg: () => "" });
    vm.runInContext(["renderRecent", "loadRecent", "setLibraryFilters"].map(extract).join("\n"), context);
    const names = () => [...$("#recent-list").innerHTML.matchAll(/recent-name">([^<]*)/g)].map((m) => m[1]);
    const item = (artist, album, title = "t") => ({ artist, album, title });
    context.renderRecent([item("a", "x"), item("a", "x", "u"), item("b", "x"), item("a", "", "single"),
        ...Array.from({ length: 20 }, (_, i) => item("c", `n${i}`))]);
    assert.deepStrictEqual(names(), ["x", "x", "single", ...Array.from({ length: 9 }, (_, i) => `n${i}`)]);
    assert.ok($("#empty-hint").classList.contains("hidden"));
    // Guest artists do not split an album. The click finds all its tracks.
    const track = (artist, album) => ({ artist, album, cover_url: album });
    context.renderRecent([track("a, guest", "x"), track("a", "x"), track("b", "y"), track("c", "y")]);
    assert.deepStrictEqual([...$("#recent-list").innerHTML.matchAll(/sfShowInLibrary\(([^)]*)\)[^]*?recent-artist">([^<]*)/g)].map((m) => m.slice(1)),
        [["'a','x','undefined'", "a"], ["'','y','undefined'", "Various artists"]]);
    Object.assign(context, { FILE_SEARCH_FIELDS: { artist: "#artist", album: "#album" }, fileState: {} });
    context.setLibraryFilters({ artist: "", album: "y" });
    assert.deepStrictEqual(JSON.parse(JSON.stringify(context.fileState.files)), { criteria: { album: "y" }, stale: true });
    context.renderRecent([]);
    assert.ok($("#recent").classList.contains("hidden"));
    assert.ok(!$("#empty-hint").classList.contains("hidden"));
    let address;
    context.fetch = async (url) => ({ json: async () => { address = url; return [track("a", "z")]; } });
    await context.loadRecent();
    assert.strictEqual(address, "/api/history/downloads?existing=1");
    assert.deepStrictEqual(names(), ["z"]);
});
