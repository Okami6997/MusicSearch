"use strict";

// app.js is one function without exports. The tests cut out what they need and run it in a `vm` context.

const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (...parts) => fs.readFileSync(path.join(__dirname, "..", ...parts), "utf8");
const APP_JS = process.env.APP_JS || path.join(__dirname, "..", "static", "js", "app.js");
const SOURCE = fs.readFileSync(APP_JS, "utf8");

// A name is a function "name", a handler "window.name" or a constant "NAME".
// Declarations in the app.js IIFE start and end at an indent of four spaces.
function declaration(name) {
    const id = name.replace(/\./g, "\\.");
    const patterns = name.startsWith("window.")
        ? [`^    ${id} = (?:async )?function[^\\n]*\\n[\\s\\S]*?^    \\};$`]
        : [`^    (?:async )?function ${id}\\([^\\n]*\\n[\\s\\S]*?^    \\}$`,
            `^    (?:const|let) ${id} =[^\\n]*;(?: *//[^\\n]*)?$`,
            `^    (?:const|let) ${id} =[\\s\\S]*?^    [\\]}];$`];
    for (const pattern of patterns) {
        const match = SOURCE.match(new RegExp(pattern, "m"));
        if (match) return match[0];
    }
    return assert.fail(`app.js has no "${name}" (renamed or removed?): ${APP_JS}`);
}

const extract = (...names) => names.map(declaration).join("\n");

// The code from the line with `start` up to the text `end`, for event listeners.
function section(start, end) {
    const from = SOURCE.indexOf(start);
    const to = SOURCE.indexOf(end, from);
    assert.ok(from >= 0 && to > from, `app.js has no section from "${start}" to "${end}": ${APP_JS}`);
    return SOURCE.slice(from, to);
}

function fakeElement(...initialClasses) {
    const classes = new Set(initialClasses);
    return {
        innerHTML: "", textContent: "", value: "", checked: false, disabled: false,
        style: { setProperty() {} }, dataset: {}, listeners: {},
        classList: {
            add: (...names) => names.forEach((c) => classes.add(c)),
            remove: (...names) => names.forEach((c) => classes.delete(c)),
            contains: (c) => classes.has(c),
            toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
        },
        addEventListener(type, fn) { this.listeners[type] = fn; },
        setAttribute() {}, querySelectorAll: () => [], remove() {},
        insertAdjacentHTML(_, html) { this.innerHTML += html; },
    };
}

// A `$` that gives the same element for the same selector.
function fakeDom(make = fakeElement) {
    const elements = new Map();
    return (selector) => {
        if (!elements.has(selector)) elements.set(selector, make(selector));
        return elements.get(selector);
    };
}

// Enough of a document for esc().
const fakeDocument = () => ({
    body: { style: {} },
    createElement: () => ({
        set textContent(v) { this.text = v == null ? "" : String(v); },
        get innerHTML() {
            return this.text.replace(/&/g, "&amp;").replace(/</g, "&lt;")
                .replace(/>/g, "&gt;").replace(/\u00a0/g, "&nbsp;");
        },
    }),
});

// Run `names` of app.js. `globals` replaces the defaults, also the real esc, escJs and jsNum.
function load(names, globals = {}) {
    const toasts = [];
    const context = vm.createContext({
        $: fakeDom(), $$: () => [], window: {}, document: fakeDocument(), URL, URLSearchParams,
        toast: (message) => toasts.push(message),
        hideAll() {}, openDialog() {}, closeDialog() {}, NO_COVER: "",
        _stopPreview() {}, _watchSentinel() {}, _unwatchSentinel() {},
        ...globals,
    });
    const real = ["esc", "escJs", "jsNum"].filter((name) => !(name in globals) && !names.includes(name));
    vm.runInContext(extract(...real, ...names), context);
    return {
        context, toasts, $: context.$, window: context.window,
        run: (code) => vm.runInContext(code, context),
    };
}

module.exports = { read, extract, section, fakeElement, fakeDom, fakeDocument, load };
