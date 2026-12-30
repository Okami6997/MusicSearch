"use strict";

const test = require("node:test");
const assert = require("node:assert");
const vm = require("node:vm");
const { load } = require("./helpers");

function show(url, data) {
    const calls = [];
    const { context, window, $ } = load(
        ["renderResolveResults", "_linkHead", "coverImg", "_optionsBtn", "fmtDuration", "previewBtn", "_previewUrl", "_noPreview", "window.sfDownloadResolvedTrack"],
        { window: { sfDownload: (...args) => calls.push(args) }, _resolvedTrackDownloadContext: null });
    const card = $("#resolve-results");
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

test("the pasted link is downloaded when a downloader reads it", () => {
    const youtube = "https://music.youtube.com/watch?v=abcdefghijk";
    const spotify = "https://open.spotify.com/track/1";
    // `used` is false when no download can start.
    for (const [url, data, used] of [
        ["https://www.pandora.com/TR:1", track("pandora"), true],
        ["https://open.qobuz.com/track/1", track("qobuz"), true],
        // Copied from a playlist, still a track link.
        [`${spotify}?context=spotify%3Aplaylist%3A2`, track("spotify"), true],
        // A match on another service does not win.
        [youtube, { ...track("youtube"), youtube: true, youtube_url: youtube,
            spotify_url: spotify, deezer_url: "https://www.deezer.com/track/1" }, true],
        ["https://open.qobuz.com/track/1", { parsed: { platform: "qobuz", type: "track" }, title: "" }, false],
        ["https://monochrome.tf", track("monochrome"), false],
        ["https://www.slsknet.org", track("slsknet"), false],
    ]) {
        assert.deepStrictEqual(show(url, data).download(), used ? { url, source: "" } : undefined, url);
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
