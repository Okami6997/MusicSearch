"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");
const extract = (pattern) => SOURCE.match(new RegExp(`^    ${pattern}[\\s\\S]*?^    \\};?$`, "m"))[0];
const CODE = [...["renderResolveResults", "_linkHead", "coverImg", "_optionsBtn", "fmtDuration"]
    .map((name) => extract(`function ${name}\\(`)), extract("window\\.sfDownloadResolvedTrack = ")].join("\n");

function show(url, data) {
    const card = { innerHTML: "", classList: { remove() {} } };
    const calls = [];
    const window = { sfDownload: (...args) => calls.push(args) };
    const context = vm.createContext({
        window, $: () => card, hideAll() {}, toast() {}, NO_COVER: "",
        esc: String, escJs: String, _resolvedTrackDownloadContext: null,
    });
    vm.runInContext(CODE, context);
    context.renderResolveResults(url, data);
    const radios = [...card.innerHTML.matchAll(/<input type="radio"[^>]*value="(\w*)" data-url="([^"]*)" onchange="([^"]*)"([^>]*)>/g)]
        .map(([, value, link, onchange, state]) => ({
            value, checked: state.includes("checked"), disabled: state.includes("disabled"),
            choose() { vm.runInContext(`(function () { ${onchange} })`, context).call({ value, dataset: { url: link } }); },
        }));
    return {
        html: card.innerHTML,
        radios,
        item: (platform) => radios.find((r) => r.value === platform),
        download(options) {
            window.sfDownloadResolvedTrack(options);
            const last = calls.pop();
            return last && { url: last[0], source: last[11] };
        },
    };
}

const track = (platform) => ({ parsed: { platform, type: "track" }, title: "Get Lucky", artist: "Daft Punk" });

test("YouTube Music is available without a URL and is the requested source", () => {
    const spotify = "https://open.spotify.com/track/1";
    const view = show(spotify, { ...track("spotify"), youtube: true, youtube_url: "", spotify_url: spotify });
    assert.strictEqual(view.item("youtube").disabled, false);
    view.item("youtube").choose();
    assert.deepStrictEqual(view.download(), { url: spotify, source: "youtube" });
});

test("a track link with a title can be downloaded, also when it was copied from a playlist", () => {
    for (const [platform, url] of [["pandora", "https://www.pandora.com/TR:1"],
        ["qobuz", "https://open.qobuz.com/track/1"],
        ["spotify", "https://open.spotify.com/track/1?context=spotify%3Aplaylist%3A2"]]) {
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

test("Best available is selected first and takes back a chosen source", () => {
    const url = "https://open.spotify.com/track/1";
    const deezer = "https://www.deezer.com/track/1";
    const view = show(url, { ...track("spotify"), spotify_url: url, deezer_url: deezer });
    assert.deepStrictEqual(view.radios.filter((r) => r.checked).map((r) => r.value), [""]);
    view.item("deezer").choose();
    assert.strictEqual(view.download({ source: "deezer" }).url, deezer);
    assert.strictEqual(view.download({ source: "" }).url, url);
    view.item("").choose();
    assert.deepStrictEqual(view.download(), { url, source: "" });
});

test("sources without the track are one line and Apple Music cannot be selected", () => {
    const view = show("u", { ...track("spotify"), apple_url: "https://music.apple.com/x", deezer_url: "d" });
    assert.match(view.html, /Not found on Tidal, Spotify, Amazon Music, Qobuz, YouTube Music, SoundCloud</);
    assert.strictEqual(view.item("apple").disabled, true);
    assert.strictEqual(view.item("qobuz"), undefined);
});
