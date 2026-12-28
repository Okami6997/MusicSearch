"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");
const RENDER = SOURCE.match(/^    function renderResolveResults\([\s\S]*?^    \}$/m)[0];
const DOWNLOAD = SOURCE.match(/^    window\.sfDownloadResolvedTrack = [\s\S]*?^    \};$/m)[0];

function show(url, data) {
    let items = [];
    const list = {
        set innerHTML(html) {
            items = [...html.matchAll(/class="platform-item (\w+)" data-platform="(\w+)" data-url="([^"]*)"/g)]
                .map(([, state, platform, link]) => ({
                    available: state === "available", dataset: { platform, url: link }, style: {},
                    addEventListener(_, fn) { this.click = fn; },
                }));
        },
        querySelectorAll: (s) => (s.includes(".available") ? items.filter((i) => i.available) : items),
    };
    const calls = [];
    const window = { sfDownload: (...args) => calls.push(args) };
    const other = { innerHTML: "", classList: { remove() {} } };
    const context = vm.createContext({
        window, $: (s) => (s === "#platform-list" ? list : other), hideAll() {}, toast() {},
        esc: String, escJs: String, _resolvedTrackDownloadContext: null,
    });
    vm.runInContext(RENDER + DOWNLOAD, context);
    context.renderResolveResults(url, data);
    return {
        item: (platform) => items.find((i) => i.dataset.platform === platform),
        download() {
            window.sfDownloadResolvedTrack();
            return calls[0] && { url: calls[0][0], source: calls[0][11] };
        },
    };
}

const track = (platform) => ({ parsed: { platform, type: "track" }, title: "Get Lucky", artist: "Daft Punk" });

test("YouTube Music is available without a URL and is the requested source", () => {
    const spotify = "https://open.spotify.com/track/1";
    const view = show(spotify, { ...track("spotify"), youtube: true, youtube_url: "", spotify_url: spotify });
    assert.strictEqual(view.item("youtube").available, true);
    view.item("youtube").click();
    assert.deepStrictEqual(view.download(), { url: spotify, source: "youtube" });
});

test("a Pandora link and a Qobuz link with a title can be downloaded", () => {
    for (const [platform, url] of [["pandora", "https://www.pandora.com/TR:1"],
        ["qobuz", "https://open.qobuz.com/track/1"]]) {
        assert.deepStrictEqual(show(url, track(platform)).download(), { url, source: "" });
    }
});

test("the pasted link wins over a match on another service", () => {
    const url = "https://music.youtube.com/watch?v=abcdefghijk";
    const view = show(url, { ...track("youtube"), youtube: true, youtube_url: url,
        spotify_url: "https://open.spotify.com/track/1", deezer_url: "https://www.deezer.com/track/1" });
    assert.deepStrictEqual(view.download(), { url, source: "" });
});

test("a pasted link without a downloader is not used", () => {
    for (const [platform, url] of [["qobuz", "https://open.qobuz.com/track/1"],
        ["monochrome", "https://monochrome.tf"], ["slsknet", "https://www.slsknet.org"]]) {
        const title = platform === "qobuz" ? "" : "Get Lucky";
        assert.strictEqual(show(url, { parsed: { platform, type: "track" }, title }).download(), undefined, platform);
    }
});
