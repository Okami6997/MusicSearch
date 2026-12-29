"use strict";

const test = require("node:test");
const assert = require("node:assert");
const { load } = require("./helpers");

test("history formats name the audio, without a bit depth", () => {
    const { context } = load(["historyFormat", "fileFormat"]);
    for (const [format, quality, shown] of [["OPUS", "LOSSLESS", "Opus"], ["MP3", "HI_RES", "MP3"],
        ["M4A", "LOSSLESS", "M4A"], ["FLAC", "LOSSLESS", "FLAC"]]) {
        assert.strictEqual(context.historyFormat({ format, quality }), shown, format);
    }
});

test("delete asks first, names the number of files, and says it for one and them for more", async () => {
    for (const [files, title, word] of [[["a"], "Delete 1 file?", "it"], [["a", "b"], "Delete 2 files?", "them"]]) {
        const asked = [], posts = [];
        const { context } = load(["deleteSelectedFiles"], {
            getSelectedFiles: () => files, confirmAction: async (q) => { asked.push([q.title, q.text]); return false; },
            fetch: async (url) => posts.push(url),
        });
        await context.deleteSelectedFiles();
        assert.deepStrictEqual(asked, [[title, `This removes ${word} from the disk. You cannot undo it.`]], title);
        assert.deepStrictEqual(posts, [], title);
    }
});

test("history dates have no seconds", async () => {
    const replies = [[{ title: "t", timestamp: 1700000045 }], []];
    const { context, $ } = load(["loadHistory", "historyFormat", "fileFormat", "fmtDate"], {
        fetch: async () => ({ json: async () => replies.shift() }), emptyState: () => "",
    });
    await context.loadHistory();
    const html = $("#history-list").innerHTML;
    assert.match(html, /2023/);
    assert.doesNotMatch(html, /\d:\d\d:\d\d/);
});

test("originals are deleted only after a yes, and a run cannot start twice", async () => {
    const posts = [], enabled = [];
    let answer = false;
    const { context, $ } = load(["doResample", "updateSelection"], {
        getSelectedFiles: () => ["a"], confirmAction: async () => answer,
        renderResampleResults() {}, folders: { resample: {} },
        fetch: async (url, options) => {
            posts.push(JSON.parse(options.body));
            context.updateSelection("resample"); // a checkbox changes during the run
            enabled.push(!$("#btn-resample").disabled);
            return { json: async () => [] };
        },
    });
    $("#resample-rate").value = "48000";
    $("#resample-delete-original").checked = true;
    await context.doResample();
    assert.strictEqual(posts.length, 0);
    answer = true;
    await context.doResample();
    assert.deepStrictEqual(posts.map((p) => [p.files, p.delete_original]), [[["a"], true]]);
    assert.deepStrictEqual([enabled, $("#btn-resample").disabled], [[false], false]);
});

test("a file row shows the file name once, also with a title tag", () => {
    const { context } = load(["renderFileRow", "renderFileMetaSummary", "fileFormat"], { fmtSize: String });
    const shown = (metadata) => context.renderFileRow({ path: "/m/x", name: "Song (1).flac", size: 1, metadata }, "analysis").split(">Song (1).flac<").length - 1;
    assert.deepStrictEqual([shown({ title: "Song" }), shown({})], [1, 1]);
});

test("a file that fails in the analysis shows its error, not a codec", () => {
    const { context, $ } = load(["renderAnalysisResults", "resultTable"]);
    context.renderAnalysisResults([{ file_path: "/a/b.opus", error: "broken" }]);
    assert.ok($("#analysis-results").innerHTML.includes('<td data-label="Error" colspan="6"><span><span class="text-danger">broken</span>'));
});

test("the update check answers in the page", async () => {
    let reply;
    const { context, $ } = load(["checkForUpdates"], { fetch: async () => ({ json: async () => reply }) });
    const says = async (data) => { reply = data; await context.checkForUpdates(); return $("#update-result").textContent; };
    const newer = { update_available: true, current: "1.5.0", latest: "1.6.0", published_at: "2027-01-02T10:00:00Z" };
    assert.match(await says(newer), /^Version 1\.6\.0 \(2027-01-02\) is available\. You have 1\.5\.0\..*docker compose pull/);
    assert.strictEqual(await says({ update_available: false, current: "1.5.0" }), "You have the latest version (1.5.0).");
    assert.strictEqual(await says({ update_available: false, current: "1.5.0", error: "Offline." }), "Could not check for updates. Offline.");
});
