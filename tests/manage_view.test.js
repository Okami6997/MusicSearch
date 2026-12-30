"use strict";

const test = require("node:test");
const assert = require("node:assert");
const { load, section, fakeElement } = require("./helpers");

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

const LIST = ["showFiles", "folderOf", "pathParts", "renderFolderRow"];
const headers = (html) => [...html.matchAll(/<div class="file-row file-folder">[\s\S]*?<\/div>/g)].map(([row]) => ({
    name: row.match(/class="file-name">([^<]*)</)[1], button: row.includes("sfDeleteAlbum"),
}));

test("the Library has one header for each folder, also over two pages, and a button only inside the library", () => {
    const { context, $ } = load(LIST, {
        folders: { files: { list: "#files-list" } }, fileState: { files: {} },
        renderFileRow: () => "", updateSelection() {},
    });
    const cases = [ // opened folder, library, files of each page, headers of each page
        ["/m", "/m/", [["/m/a.flac", "/m/A/X/1.flac"], ["/m/A/X/2.flac", "/m/B <i>/1.flac"]],
            [[["m", false], ["A / X", true]], [["B &lt;i&gt;", true]]]],
        ["/m/A/X/", "/m", [["/m/A/X/1.flac"]], [[["X", true]]]],
        ["/", "/m", [["/mx/1.flac"]], [[["mx", false]]]],
        ["/m", "/m", [["/m/AC\\DC/1.flac"]], [[["AC\\DC", true]]]],
    ];
    for (const [path, library, pages, expected] of cases) {
        context.fileState.files = { path, library, files: [] };
        const shown = pages.map((files, i) => {
            $("#files-list").innerHTML = "";
            context.showFiles("files", files.map((f) => ({ path: f })), { append: i > 0 });
            return headers($("#files-list").innerHTML).map((h) => [h.name, h.button]);
        });
        assert.deepStrictEqual(shown, expected, path);
    }
});

test("a folder checkbox shows which of its songs are selected", () => {
    const rows = [["/m/A/1.flac", true], ["/m/A/2.flac", true], ["/m/B/1.flac", true], ["/m/B/2.flac", false], ["/m/C/1.flac", false]]
        .map(([value, checked]) => ({ value, checked }));
    const boxes = ["/m/A", "/m/B", "/m/C"].map((value) => ({ value }));
    const { context } = load(["updateSelection", "folderOf"], {
        folders: { files: { list: "#files-list" } }, getSelectedFiles: () => rows.filter((r) => r.checked),
        $$: (selector) => (selector.endsWith(".file-check-folder") ? boxes : rows),
    });
    context.updateSelection("files");
    assert.deepStrictEqual(boxes.map((b) => [b.checked, b.indeterminate]), [[true, false], [false, true], [false, false]]);
});

test("a folder checkbox selects the songs of its own folder only", () => {
    const rows = ["/m/A/1.flac", "/m/A/2.flac", "/m/AB/1.flac", "/m/A/B/1.flac"].map((value) => ({ value, checked: false }));
    const app = load(["folderOf"], {
        folders: { files: { input: "#files-path", list: "#files-list" } }, updateSelection() {}, loadFolder() {}, $$: () => rows,
    });
    app.run(section("    for (const [page, { input, list }]", "    // The download folder opens"));
    const change = app.$("#files-list").listeners.change;
    for (const checked of [true, false]) {
        change({ target: Object.assign(fakeElement("file-check-folder"), { value: "/m/A", checked }) });
        assert.deepStrictEqual(rows.map((r) => r.checked), [checked, checked, false, false]);
    }
});

test("a deleted album leaves the list without a reload, and the next page still fits", () => {
    const setup = (state) => {
        const boxes = [["/m/A", "file-check-folder"], ["/m/A/1.flac"], ["/m/A/2.flac"], ["/m/AB", "file-check-folder"], ["/m/AB/1.flac"]]
            .map(([value, ...classes]) => {
                const box = Object.assign(fakeElement(...classes), { value });
                box.closest = () => ({ remove: () => box.removed = true });
                return box;
            });
        const { context } = load(["dropFolder", "folderOf"], {
            fileState: { files: { files: ["/m/A/1.flac", "/m/A/2.flac", "/m/AB/1.flac"].map((path) => ({ path })), offset: 3, folder: "/m/AB", ...state } },
            $$: () => boxes, markStale() {}, updateSelection() {}, $: () => ({ focus() {} }),
        });
        return { drop: context.dropFolder, state: context.fileState.files, left: () => boxes.filter((b) => !b.removed).map((b) => b.value) };
    };
    const first = setup();
    assert.strictEqual(first.drop("/m/A"), true);
    assert.deepStrictEqual([first.left(), first.state.offset, first.state.folder], [["/m/AB", "/m/AB/1.flac"], 1, "/m/AB"]);
    assert.strictEqual(first.drop("/m/AB"), false, "an empty list needs its message");
    // A song that came into the last folder is on the next page and needs a header again.
    const last = setup();
    last.drop("/m/AB");
    assert.deepStrictEqual([last.state.offset, last.state.folder], [2, ""]);
    assert.strictEqual(setup({ loading: true }).drop("/m/A"), false);
});

test("the download folder opens when the opened folder is gone, but not after another error", async () => {
    for (const [error, opened] of [["Directory not found: /m/A", ["/m/A", "/m"]], ["Permission denied", ["/m/A"]]]) {
        const paths = [];
        const { context, $ } = load(["reopenFolder", "loadFolder", "loadFolderPage"], {
            folders: { files: { input: "#files-path", list: "#files-list" } }, fileState: { files: { criteria: { q: "x" } } },
            updateSelection() {}, showFiles() {}, emptyState: (title, hint) => hint,
            fillDownloadDir: async () => { $("#files-path").value ||= "/m"; },
            fetch: async (url) => {
                const params = new URLSearchParams(url.split("?")[1]);
                assert.strictEqual(params.get("q"), "x", "the search stays");
                paths.push(params.get("path"));
                return { json: async () => (paths.at(-1) === "/m/A" ? { error } : { files: [] }) };
            },
        });
        $("#files-path").value = "/m/A";
        await context.reopenFolder("files");
        assert.deepStrictEqual(paths, opened);
    }
});

test("a click on a tab opens the download folder when the opened folder is gone", async () => {
    const tab = Object.assign(fakeElement(), { dataset: { page: "analysis" } }), opened = [];
    const app = load([], {
        folders: { analysis: {} }, fileState: { analysis: {} }, getSelectedFiles: () => [], fillDownloadDir: async () => {},
        reopenFolder: (page) => opened.push(page), $$: () => [tab],
    });
    app.run(section("    // The download folder opens with its page.", '    $("#btn-load-files")'));
    await tab.listeners.click();
    assert.deepStrictEqual(opened, ["analysis"]);
});

test("delete album says what goes, then deletes and reloads", async () => {
    const cases = [ // info, dialog text, answer, toast, reloads
        [{ songs: ["1"], others: [], folders: 0 }, "This removes 1 song from the disk. You cannot undo it.", {}, 'Deleted "Al"', 0],
        [{ songs: ["1", "2"], others: ["cover.jpg"], folders: 2 },
            "This removes 2 songs and 1 other file (cover.jpg) from the disk. You cannot undo it. Its subfolders stay.",
            { errors: [{ error: "read only" }] }, "Could not delete 1 file. read only", 1],
        [{ songs: ["1", "2"], others: ["a", "b", "c", "d", "e"], folders: 0 },
            "This removes 2 songs and 5 other files (a, b, c and 2 more) from the disk. You cannot undo it.", { kept: 1 }, 'Deleted "Al"', 1],
        [{ songs: ["1"], others: [], folders: 0 }, "This removes 1 song from the disk. You cannot undo it.", { page: { offset: 100 } }, 'Deleted "Al"', 1],
        [{ songs: ["1"], others: [], folders: 0 }, "This removes 1 song from the disk. You cannot undo it.", { page: { hasMore: false } }, 'Deleted "Al"', 1],
    ];
    for (const [info, text, { errors = [], kept = 0, page }, toast, expected] of cases) {
        const asked = [], posts = [];
        const fileState = { files: { offset: 50, hasMore: true } };
        let reloads = 0;
        const { window, toasts } = load(["window.sfDeleteAlbum", "_plural", "_deletingAlbum"], {
            confirmAction: async (q) => { asked.push([q.title, q.text, q.action]); return true; },
            reloadChangedFiles: () => reloads++, dropFolder: () => true, fileState, _dialogs: [],
            fetch: async (url, options) => {
                if (options) posts.push([url, JSON.parse(options.body)]);
                if (options) Object.assign(fileState.files, page); // the next page came during the deletion
                return { json: async () => (options ? { errors, kept } : { name: "Al", ...info }) };
            },
        });
        await window.sfDeleteAlbum("/m/Al");
        assert.deepStrictEqual(asked, [['Delete "Al"?', text, "Delete album"]]);
        assert.deepStrictEqual(posts, [["/api/files/album/delete", { path: "/m/Al", files: [...info.songs, ...info.others] }]]);
        assert.deepStrictEqual([toasts, reloads], [[toast], expected]);
    }
});

test("cancel deletes no album, and a second click does not change the dialog", async () => {
    const asked = [], posts = [], answers = [];
    const tick = () => new Promise((resolve) => setImmediate(resolve));
    const _dialogs = [];
    const { window } = load(["window.sfDeleteAlbum", "_plural", "_deletingAlbum"], {
        _dialogs,
        confirmAction: (q) => { asked.push(q.title); return new Promise((resolve) => answers.push(resolve)); },
        fetch: async (url, options) => {
            if (options) posts.push(url);
            return { json: async () => ({ name: url.slice(-1), songs: ["1"], others: [], folders: 0 }) };
        },
    });
    const first = window.sfDeleteAlbum("A");
    await window.sfDeleteAlbum("B");
    await tick();
    answers.pop()(false);
    await first;
    assert.deepStrictEqual([asked, posts], [['Delete "A"?'], []]);
    // After the first one ends, the button works again.
    const next = window.sfDeleteAlbum("B");
    await tick();
    answers.pop()(false);
    await next;
    assert.deepStrictEqual([asked, posts], [['Delete "A"?', 'Delete "B"?'], []]);
    // Another dialog came first: it stays as it is.
    _dialogs.push({});
    await window.sfDeleteAlbum("C");
    assert.strictEqual(asked.length, 2);
});
