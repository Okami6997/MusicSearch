/* SongsFetch - Frontend Application */

(function () {
    "use strict";

    // ── State ───────────────────────────────────────────────
    let queueData = [];
    let scheduledResampleJobs = [];
    const socket = io();

    // ── Pagination / lazy-load state ────────────────────────
    const _sectionObservers = new Map();

    // ── DOM refs ────────────────────────────────────────────
    const $ = (s) => document.querySelector(s);
    const $$ = (s) => document.querySelectorAll(s);

    const searchInput = $("#search-input");
    const loading = $("#loading");
    const empty = $("#empty");
    const queueModal = $("#queue-modal");
    const settingsModal = $("#settings-modal");
    const searchFilterModal = $("#search-filter-modal");
    const queueBadge = $("#queue-badge");

    // ── Dialogs ─────────────────────────────────────────────
    // A .modal closes through its [data-close] button, so Escape and the overlay keep its side effects.
    const _dialogs = [];   // open ones, the last is on top
    const FOCUSABLE = 'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
    const _controls = (modal) => [...modal.querySelectorAll(FOCUSABLE)].filter((el) => el.getClientRects().length);

    function openDialog(modal) {
        if (!_dialogs.some((d) => d.modal === modal)) _dialogs.push({ modal, opener: document.activeElement });
        modal.style.zIndex = 1000 + _dialogs.length;
        modal.classList.remove("hidden");
        document.body.style.overflow = "hidden";
        (modal.querySelector("[data-autofocus]") || _controls(modal)[0])?.focus();
    }

    function closeDialog(modal) {
        modal.classList.add("hidden");
        const i = _dialogs.findIndex((d) => d.modal === modal);
        if (i < 0) return;
        const [{ opener }] = _dialogs.splice(i, 1);
        if (!_dialogs.length) document.body.style.overflow = "";
        if (opener?.isConnected) opener.focus();
    }

    const _dismiss = (modal) => modal.querySelector("[data-close]").click();

    document.addEventListener("click", (e) => {
        if (e.target.classList.contains("modal-overlay")) _dismiss(e.target.parentElement);
    });

    document.addEventListener("keydown", (e) => {
        const top = _dialogs[_dialogs.length - 1]?.modal;
        if (!top) return;
        if (e.key === "Escape") {
            e.preventDefault();
            _dismiss(top);
        } else if (e.key === "Tab") {
            const all = _controls(top);
            const edge = e.shiftKey ? all[0] : all[all.length - 1];
            if (document.activeElement !== edge && top.contains(document.activeElement)) return;
            e.preventDefault();
            (e.shiftKey ? all[all.length - 1] : all[0])?.focus();
        } else if (e.key === "Enter" && !e.isComposing && e.target.matches("input") && top.contains(e.target)) {
            const main = top.querySelector(".modal-footer .btn-primary:not(:disabled)");
            if (!main) return;
            e.preventDefault();
            main.click();
        }
    });

    /** Ask before a destructive step. Resolves to true only on the action button. */
    function confirmAction({ title, text, action, danger = true }) {
        const modal = $("#confirm-modal");
        const ok = $("#confirm-ok");
        $("#confirm-title").textContent = title;
        $("#confirm-text").textContent = text;
        ok.textContent = action;
        ok.className = danger ? "btn-danger" : "btn-primary";
        return new Promise((resolve) => {
            const done = (answer) => { closeDialog(modal); resolve(answer); };
            ok.onclick = () => done(true);
            $("#confirm-cancel").onclick = () => done(false);
            openDialog(modal);
        });
    }

    // ── Page Navigation ─────────────────────────────────────
    $$(".nav-tab").forEach((tab) => {
        tab.addEventListener("click", () => {
            $$(".nav-tab").forEach((t) => { t.classList.remove("active"); t.removeAttribute("aria-current"); });
            $$(".page").forEach((p) => p.classList.remove("active"));
            tab.classList.add("active");
            tab.setAttribute("aria-current", "page");
            $(`#page-${tab.dataset.page}`).classList.add("active");
            if (tab.dataset.page === "history") loadHistory();
            if (tab.dataset.page === "resample") refreshResampleSchedules();
        });
    });

    // ── Search and link field ───────────────────────────────
    // The link in the text, or "". Share text has words around it. Hosts as in backend/songlink.py.
    function _linkIn(text) {
        const found = String(text).match(/(?:https?:\/\/|(?<![\w.@/-]))(?:[\w-]+\.)*(?:open\.spotify\.com|tidal\.com|music\.amazon(?:\.[a-z]+)+|deezer\.com|(?:music|itunes)\.apple\.com|youtube\.com|youtu\.be|soundcloud\.com|qobuz\.com|pandora\.com|monochrome\.tf|slsknet\.org|slskd\.net)\/\S*|spotify:(?:track|album|playlist):\S+/i)
            || String(text).match(/https?:\/\/\S+/i);
        if (!found) return "";
        const link = found[0].replace(/[.,;:!?)\]}>"']+$/, "");
        if (/^spotify:/i.test(link)) return link;
        // A phone can write the host with a capital letter.
        const [, scheme, host, rest] = link.match(/^(https?:\/\/)?([^/?#]*)([^]*)$/i);
        return (scheme || "https://").toLowerCase() + host.toLowerCase() + rest;
    }
    const _isLink = (value) => !!_linkIn(value);
    const _syncSearchButton = () => { $("#btn-search").textContent = _isLink(searchInput.value) ? "Open link" : "Search"; };
    searchInput.addEventListener("input", _syncSearchButton);
    $("#search-form").addEventListener("submit", (e) => {
        e.preventDefault();
        if (_isLink(searchInput.value)) doResolve();
        else doSearch();
    });

    // ── Advanced Search Toggle ──────────────────────────────
    const advancedToggle = $("#btn-advanced-toggle");
    const advancedFields = $("#advanced-search-fields");
    const searchTrackInput = $("#search-track");
    const searchArtistInput = $("#search-artist");
    const searchAlbumInput = $("#search-album");
    let _advancedMode = false;

    if (advancedToggle && advancedFields) {
        advancedToggle.addEventListener("click", () => {
            _advancedMode = !_advancedMode;
            advancedFields.classList.toggle("hidden", !_advancedMode);
            advancedToggle.setAttribute("aria-expanded", String(_advancedMode));
            if (_advancedMode) {
                // Seed advanced fields from the main input
                const mainVal = searchInput.value.trim();
                if (mainVal && !_isLink(mainVal) && !searchTrackInput.value && !searchArtistInput.value && !searchAlbumInput.value) {
                    searchTrackInput.value = mainVal;
                }
                searchTrackInput.focus();
            } else {
                // Collapse: compose main input from advanced fields if they have values
                const combined = _buildAdvancedQuery();
                if (combined) searchInput.value = combined;
                _syncSearchButton();
                searchInput.focus();
            }
        });
    }

    function _buildAdvancedQuery() {
        const t = (searchTrackInput && searchTrackInput.value.trim()) || "";
        const a = (searchArtistInput && searchArtistInput.value.trim()) || "";
        const al = (searchAlbumInput && searchAlbumInput.value.trim()) || "";
        const parts = [];
        if (t) parts.push(t);
        if (a) parts.push(a);
        if (al) parts.push(al);
        return parts.join(" ");
    }

    function _getSearchQuery() {
        return (_advancedMode && _buildAdvancedQuery()) || searchInput.value.trim();
    }

    function _getAdvancedParams() {
        if (!_advancedMode) return "";
        const t = (searchTrackInput && searchTrackInput.value.trim()) || "";
        const a = (searchArtistInput && searchArtistInput.value.trim()) || "";
        const al = (searchAlbumInput && searchAlbumInput.value.trim()) || "";
        const params = [];
        if (t) params.push(`track=${encodeURIComponent(t)}`);
        if (a) params.push(`artist=${encodeURIComponent(a)}`);
        if (al) params.push(`album=${encodeURIComponent(al)}`);
        return params.join("&");
    }

    // ── Search state ────────────────────────────────────────
    const RESULT_PAGE_SIZE = 50;
    const RESULT_KINDS = ["tracks", "artists", "albums"];
    let _latestSearchPayload = null;   // unfiltered, rows in the order of arrival
    let _searchSeq = 0;                // a newer search or link makes older answers void
    let _searching = false;
    let _resultTab = "tracks";
    let _resultLimit = RESULT_PAGE_SIZE;
    let _resultDrawn = 0;              // rows of the tab that are in the page

    const _defaultSearchFilters = {
        sections: { tracks: true, artists: true, albums: true },
        services: {
            qobuz: true,
            itunes: true,
            youtube: true,
            deezer: true,
            soundcloud: true,
            tidal: true,
            spotify: true,
            amazon: true,
        },
    };
    let _searchFilters = JSON.parse(JSON.stringify(_defaultSearchFilters));

    function _isSectionEnabled(sectionKey) {
        return !!(_searchFilters.sections && _searchFilters.sections[sectionKey]);
    }

    function _normalizeServiceKey(track) {
        const src = String(track?.source || "").toLowerCase();
        if (src === "apple" || src === "apple_music") return "itunes";
        if (src === "youtube_music") return "youtube";
        return src;
    }

    function _isServiceEnabled(item) {
        const key = _normalizeServiceKey(item);
        if (!key) return true;
        if (!Object.prototype.hasOwnProperty.call(_searchFilters.services, key)) return true;
        return !!_searchFilters.services[key];
    }

    function _applyServiceFiltersToItems(items) {
        // Generic filter for albums, artists, etc.
        return (items || []).filter((item) => _isServiceEnabled(item));
    }

    function _renderSearchFilterSummary() {
        const summaryEl = $("#search-filter-summary");
        if (!summaryEl) return;
        const services = Object.values(_searchFilters.services);
        const on = services.filter(Boolean).length;
        const sections = Object.values(_searchFilters.sections);
        const shown = sections.filter(Boolean).length;
        summaryEl.textContent = (on === services.length ? "All services" : `${on} of ${services.length} services`)
            + (shown === sections.length ? "" : `, ${shown} of ${sections.length} sections`);
    }

    function _syncSearchFilterModalFromState() {
        $$("#search-filter-modal .search-filter-toggle").forEach((el) => {
            const type = el.dataset.filterType;
            const key = el.dataset.key;
            if (type === "section") el.checked = !!_searchFilters.sections[key];
            if (type === "service") el.checked = !!_searchFilters.services[key];
        });
    }

    function _applySearchFilterModalToState() {
        const next = JSON.parse(JSON.stringify(_defaultSearchFilters));
        $$("#search-filter-modal .search-filter-toggle").forEach((el) => {
            const type = el.dataset.filterType;
            const key = el.dataset.key;
            if (type === "section") next.sections[key] = !!el.checked;
            if (type === "service") next.services[key] = !!el.checked;
        });
        _searchFilters = next;
        _renderSearchFilterSummary();
    }

    function _dedupeKey(item, kind) {
        if (!item) return "";
        if (kind === "artists") {
            return `${item.source || ""}|${item.id || ""}|${item.name || ""}`;
        }
        if (kind === "albums") {
            return `${item.source || ""}|${item.id || ""}|${item.title || ""}|${item.artist || ""}`;
        }
        return `${item.source || ""}|${item.id || ""}|${item.url || ""}|${item.isrc || ""}|${item.title || ""}|${item.artist || ""}`;
    }

    function _mergeUnique(existing, incoming, kind) {
        const out = Array.isArray(existing) ? [...existing] : [];
        const seen = new Set(out.map((x) => _dedupeKey(x, kind)));
        for (const row of (Array.isArray(incoming) ? incoming : [])) {
            const key = _dedupeKey(row, kind);
            if (!key || !seen.has(key)) {
                out.push(row);
                seen.add(key);
            }
        }
        return out;
    }

    function _composeMergedTracks(baseTracks, youtubeTracks, deezerTracks, soundcloudTracks) {
        let merged = _mergeUnique([], baseTracks || [], "tracks");
        merged = _mergeUnique(merged, youtubeTracks || [], "tracks");
        merged = _mergeUnique(merged, deezerTracks || [], "tracks");
        merged = _mergeUnique(merged, soundcloudTracks || [], "tracks");
        return merged;
    }

    function _rerenderSearchFromState() {
        _resetResultRows();
        _renderResults();
    }

    async function doSearch() {
        const q = _getSearchQuery();
        if (!q) return;
        const seq = ++_searchSeq;
        _searching = true;
        _latestSearchPayload = null;
        _resultTab = "tracks";
        _resetResultRows();
        showLoading("Searching...");

        socket.off("search_partial");
        socket.on("search_partial", (payload) => {
            if (seq === _searchSeq && _searching && (!payload.q || payload.q === q)) _applyPartialResults(payload);
        });

        try {
            const sid = socket.id || "";
            const advParams = _getAdvancedParams();
            let url = `/api/search?q=${encodeURIComponent(q)}&sid=${encodeURIComponent(sid)}`;
            if (advParams) url += `&${advParams}`;
            const resp = await fetch(url);
            const data = await resp.json();
            if (seq !== _searchSeq) return;
            if (data.error) throw new Error(data.error);
            const shown = _latestSearchPayload || {};
            const tracks = _composeMergedTracks(data.tracks, data.youtube_tracks, data.deezer_tracks, data.soundcloud_tracks);
            _searching = false;
            // The rows on screen stay where they are, so new rows go to the end.
            _latestSearchPayload = {
                source: data.source,
                source_status: data.source_status,
                tracks: _mergeUnique(shown.tracks, tracks, "tracks"),
                artists: _mergeUnique(shown.artists, data.artists, "artists"),
                albums: _mergeUnique(shown.albums, data.albums, "albums"),
            };
            _renderResults();
        } catch (e) {
            if (seq !== _searchSeq) return;
            _searching = false;
            _latestSearchPayload = null;
            _resetResultRows();
            showFailure("Search failed", e.message);
        }
    }

    /** Apply incremental partial results from a SocketIO search_partial event. */
    function _applyPartialResults({ section, data, source }) {
        // Each service also sends its tracks as "tracks", so the other sections add nothing.
        if (!RESULT_KINDS.includes(section) || !data?.length) return;
        const next = _latestSearchPayload || { tracks: [], artists: [], albums: [] };
        next[section] = _mergeUnique(next[section], data, section);
        if (source) next.source = source;
        _latestSearchPayload = next;
        _renderResults();
    }

    // ── Individual row renderers ────────────────────────────────────────

    const NO_COVER = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='-12 -12 48 48' fill='none' stroke='%23b09a77' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M9 18V5l12-2v13'/%3E%3Ccircle cx='6' cy='18' r='3'/%3E%3Ccircle cx='18' cy='16' r='3'/%3E%3C/svg%3E";
    // "error" does not bubble, so listen in the capture phase.
    document.addEventListener("error", (e) => {
        if (e.target.matches?.("img.track-cover, img.detail-modal-cover") && e.target.getAttribute("src") !== NO_COVER) e.target.src = NO_COVER;
    }, true);

    function coverImg(url) {
        return `<img class="track-cover" src="${url ? esc(url) : NO_COVER}" alt="" loading="lazy">`;
    }

    function _plural(count, word) {
        return `${count} ${word}${Number(count) === 1 ? "" : "s"}`;
    }

    // `call` is script for the click handler. It reads the name `options`.
    // `source` is script for the source that the dialog opens with.
    function _optionsBtn(title, call, source) {
        return `<button type="button" class="icon-btn" aria-label="Download options${title ? ` for ${esc(title)}` : ""}" title="Download options" onclick="window.sfWithOptions('${escJs(title || '')}',(options)=>${call}${source ? `,${source}` : ""})"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/></svg></button>`;
    }

    function _trackButtons(t) {
        const args = `'${escJs(t.url || '')}','${escJs(t.isrc || '')}','${escJs(t.title || '')}','${escJs(t.artist || '')}','${escJs(t.album || '')}','${escJs(t.cover_url || '')}',${jsNum(t.duration_ms)},${jsNum(t.track_number)},${jsNum(t.total_tracks)},${jsNum(t.disc_number)},'${escJs(t.year || '')}'`;
        const albumArtist = `'${escJs(t.album_artist || '')}'`;
        return `${previewBtn(t)}
                <button type="button" class="btn-dl" onclick="window.sfDownload(${args},'',undefined,${albumArtist})">Download</button>
                ${_optionsBtn(t.title, `window.sfDownload(${args},'',options,${albumArtist})`)}`;
    }

    function _renderTrackRow(t, searchSource) {
        return `<div class="track-row">
            ${coverImg(t.cover_url)}
            <div class="track-info">
                <div class="track-title">${esc(t.title)}</div>
                <div class="track-artist">${esc(t.artist)}${t.album ? ' · ' + esc(t.album) : ''}</div>
                <div class="track-meta">${serviceBadge(t.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}${t.hires ? ' <span>Hi-Res</span>' : ''}${t.sample_rate ? ' <span>' + esc(t.sample_rate) + 'kHz/' + esc(t.bit_depth) + 'bit</span>' : ''}</div>
            </div>
            <span class="track-duration">${fmtDuration(t.duration_ms)}</span>
            <div class="track-actions">
                ${_trackButtons(t)}
            </div>
        </div>`;
    }

    function _renderArtistRow(a, searchSource) {
        const src = escJs(a.source || searchSource || 'qobuz');
        return `<div class="track-row artist-row">
                ${coverImg(a.image_url)}
                <div class="track-info">
                    <div class="track-title">${esc(a.name)}</div>
                    <div class="track-artist">${a.albums_count ? esc(_plural(a.albums_count, "album")) : 'Artist'}</div>
                    <div class="track-meta">${serviceBadge(a.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}</div>
                </div>
                <div class="track-actions album-actions">
                    <button type="button" class="btn-ghost" onclick="window.sfOpenDetailModal('artist','${escJs(a.id || '')}','${src}','${escJs(a.name || '')}','','${escJs(a.image_url || '')}')">View</button>
                </div>
            </div>`;
    }

    function _renderAlbumRow(al, searchSource) {
        const src = escJs(al.source || searchSource || 'qobuz');
        const args = `'${escJs(al.id || '')}','${src}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}'`;
        return `<div class="track-row album-row">
                ${coverImg(al.cover_url)}
                <div class="track-info">
                    <div class="track-title">${esc(al.title)}</div>
                    <div class="track-artist">${esc(al.artist)}${al.tracks_count ? ' · ' + esc(_plural(al.tracks_count, "track")) : ''}${al.release_date ? ' · ' + esc(al.release_date.substring(0, 4)) : ''}</div>
                    <div class="track-meta">${serviceBadge(al.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}${al.hires ? ' <span>Hi-Res</span>' : ''}</div>
                </div>
                <div class="track-actions album-actions">
                    <button type="button" class="btn-ghost" onclick="window.sfOpenDetailModal('album','${escJs(al.id || '')}','${src}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">View</button>
                    <button type="button" class="btn-dl" onclick="window.sfDownloadAlbum(${args})">Download album</button>
                    ${_optionsBtn(al.title, `window.sfDownloadAlbum(${args},options)`)}
                </div>
            </div>`;
    }

    /** One row of a track list in the album dialog and the link view. */
    function _renderAlbumTrackRow(t, number) {
        return `<div class="expand-row">
                    <span class="expand-index">${esc(String(number).padStart(2, "0"))}</span>
                    <span class="expand-main">${esc(t.title || "Untitled")}${t.artist ? ` <span class="text-muted">- ${esc(t.artist)}</span>` : ""}</span>
                    <span class="expand-time">${fmtDuration(t.duration_ms || 0)}</span>
                    <span class="expand-action">
                        ${_trackButtons(t)}
                    </span>
                </div>`;
    }

    function _collectionActions(tracks, title, fn, args = "") {
        const lengths = tracks.map((t) => Number(t.duration_ms));
        const total = lengths.every((ms) => ms > 0) ? `, ${Math.round(lengths.reduce((a, b) => a + b, 0) / 60000)} min` : "";
        return `<div class="collection-actions">
                <button type="button" class="btn-primary" onclick="${fn}(${args})">Download all</button>
                ${_optionsBtn(title, `${fn}(${args}${args ? "," : ""}options)`)}
                <span class="hint">${_plural(tracks.length, "track")}${total}</span>
            </div>`;
    }

    // ── Result tabs and list ────────────────────────────────

    function _visibleResults() {
        const d = _latestSearchPayload || {};
        return Object.fromEntries(RESULT_KINDS.map((kind) =>
            [kind, _isSectionEnabled(kind) ? _applyServiceFiltersToItems(d[kind] || []) : []]));
    }

    // The preview stops because its row goes away.
    function _resetResultRows() {
        _stopPreview();
        _unwatchSentinel("results-sentinel");
        _resultDrawn = 0;
        _resultLimit = RESULT_PAGE_SIZE;
        $("#tracks-list").innerHTML = "";
    }

    // Adds rows only, so the scroll position and a playing preview survive.
    function _renderResults() {
        if (!_latestSearchPayload) return;
        const results = _visibleResults();
        const found = RESULT_KINDS.filter((kind) => results[kind].length);
        if (_searching && !found.length) return;
        hideAll();
        $("#search-results").classList.remove("hidden");
        _renderUnavailable();
        $("#search-progress").textContent = _searching ? "Searching more services..." : "";

        if (!_searching && !results[_resultTab].length && found.length) {
            _resetResultRows();
            _resultTab = found[0];
        }
        for (const kind of RESULT_KINDS) {
            const tab = $(`#result-tab-${kind}`);
            tab.disabled = !results[kind].length;
            tab.classList.toggle("active", kind === _resultTab);
            tab.setAttribute("aria-pressed", String(kind === _resultTab));
            $(`#result-count-${kind}`).textContent = results[kind].length;
        }

        const list = $("#tracks-list");
        const items = results[_resultTab];
        const row = { tracks: _renderTrackRow, artists: _renderArtistRow, albums: _renderAlbumRow }[_resultTab];
        if (!items.length) {
            _resultDrawn = 0;
            list.innerHTML = _searching ? `<p class="text-muted">Waiting for ${_resultTab}...</p>`
                : '<div class="empty-state"><p class="empty-title">No results found</p><p class="hint">Try other words, or change the filter.</p></div>';
        } else {
            if (!_resultDrawn) list.innerHTML = "";
            const next = items.slice(_resultDrawn, _resultLimit);
            list.insertAdjacentHTML("beforeend", next.map((item) => row(item, _latestSearchPayload.source || "qobuz")).join(""));
            _resultDrawn += next.length;
        }
        const more = _resultDrawn < items.length;
        $("#results-sentinel").classList.toggle("hidden", !more);
        // Watch again each time: an observer only reports a change.
        if (more) _watchSentinel("results-sentinel", () => { _resultLimit += RESULT_PAGE_SIZE; _renderResults(); });
        else _unwatchSentinel("results-sentinel");
    }

    $$("#result-tabs .tab").forEach((tab) => {
        tab.addEventListener("click", () => {
            _resetResultRows();
            _resultTab = tab.dataset.result;
            _renderResults();
        });
    });

    $$(".nav-tab").forEach((tab) => {
        tab.addEventListener("click", () => { if (tab.dataset.page !== "search") _stopPreview(); });
    });

    // Names a service only when every one of its tasks failed. Keys match the filter modal.
    function _renderUnavailable() {
        const names = { qobuz: "Qobuz", itunes: "Apple Music", youtube: "YouTube Music", deezer: "Deezer",
            soundcloud: "SoundCloud", tidal: "Tidal", spotify: "Spotify", amazon: "Amazon Music" };
        const status = Object.entries(_latestSearchPayload?.source_status || {});
        const failed = Object.keys(names).filter((service) => {
            const tasks = status.filter(([task]) => task.startsWith(`${service}_`));
            return tasks.length && tasks.every(([, t]) => t.status !== "healthy") && _isServiceEnabled({ source: service });
        });
        const line = $("#search-unavailable");
        line.textContent = failed.length ? `Not available: ${failed.map((s) => names[s]).join(", ")}` : "";
        line.classList.toggle("hidden", !failed.length);
    }

    // ── URL Resolve ─────────────────────────────────────────
    let _resolvedTrackDownloadContext = null;

    async function doResolve() {
        const url = _linkIn(searchInput.value);
        if (!url) return;
        const seq = ++_searchSeq;
        _searching = false;
        _latestSearchPayload = null;
        _resetResultRows();
        showLoading("Opening link...");
        try {
            const resp = await fetch(`/api/resolve?url=${encodeURIComponent(url)}`);
            const data = await resp.json();
            if (seq !== _searchSeq) return;
            if (data.error) throw new Error(data.error);
            const parsed = data.parsed || {};
            // An album or playlist link: expand it into tracks
            if (parsed.type === "album" || parsed.type === "playlist") {
                const listResp = await fetch(`/api/resolve/${parsed.type}?url=${encodeURIComponent(url)}`);
                const list = await listResp.json();
                if (seq !== _searchSeq) return;
                if (!list.tracks?.length) throw new Error(list.error || `Could not open this ${parsed.type}.`);
                (parsed.type === "album" ? renderAlbumResults : renderPlaylistResults)(url, list, data);
                return;
            }
            renderResolveResults(url, data);
        } catch (e) {
            if (seq !== _searchSeq) return;
            showFailure("Could not open this link", e.message);
        }
    }

    function _linkHead(cover, title, lines) {
        // An <img>, not a CSS url(): the cover address comes from a service.
        const backdrop = cover ? `<img class="link-backdrop" src="${esc(cover)}" alt="" aria-hidden="true">` : "";
        return `<div class="link-head">
                ${backdrop}
                ${coverImg(cover)}
                <div><h2>${esc(title)}</h2>${lines.filter(Boolean).map((line) => `<p>${esc(line)}</p>`).join("")}</div>
            </div>`;
    }

    function _renderCollection(cover, title, lines, tracks, download, number) {
        hideAll();
        const card = $("#resolve-results");
        card.classList.remove("hidden");
        card.innerHTML = `${_linkHead(cover, title, lines)}
            ${_collectionActions(tracks, title, download)}
            <div class="expand-list">${tracks.map((t, i) => _renderAlbumTrackRow(t, number(t, i))).join("")}</div>`;
    }

    function renderAlbumResults(url, albumData, resolveData) {
        const tracks = albumData.tracks || [];
        const first = tracks[0] || {};
        _renderCollection(first.cover_url || resolveData?.cover_url,
            first.album || resolveData?.album || resolveData?.title || "Album",
            [first.artist || resolveData?.artist], tracks, "window._sfDownloadAlbumTracks",
            (t, i) => t.track_number || i + 1);

        // Store tracks for "Download All" button
        window._albumTracksCache = tracks;
        window._sfDownloadAlbumTracks = async function(options) {
            const tks = window._albumTracksCache || [];
            if (!tks.length) return;
            try {
                const resp = await fetch("/api/download/batch", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ tracks: tks, options }),
                });
                const data = await resp.json();
                if (data.error) throw new Error(data.error);
                toast(`Queued ${tks.length} album tracks`, "success");
                updateQueueBadge();
            } catch (e) {
                toast(e.message, "error");
            }
        };
    }

    function renderPlaylistResults(url, playlistData, resolveData) {
        const tracks = playlistData.tracks || [];
        const platform = { spotify: "Spotify", youtube: "YouTube", apple_music: "Apple Music",
            soundcloud: "SoundCloud" }[playlistData.platform] || playlistData.platform;
        const kind = platform ? `${platform} playlist` : "Playlist";
        _renderCollection(tracks[0]?.cover_url, resolveData?.title || kind, [resolveData?.title ? kind : "", playlistData.notice], tracks, "window._sfDownloadPlaylistTracks",
            (t, i) => i + 1);

        window._playlistTracksCache = tracks;
        window._sfDownloadPlaylistTracks = async function(options) {
            const tks = window._playlistTracksCache || [];
            if (!tks.length) return;
            try {
                const resp = await fetch("/api/download/batch", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ tracks: tks, options }),
                });
                const data = await resp.json();
                if (data.error) throw new Error(data.error);
                toast(`Queued ${tks.length} playlist tracks`, "success");
                updateQueueBadge();
            } catch (e) {
                toast(e.message, "error");
            }
        };
    }

    function renderResolveResults(url, data) {
        hideAll();
        const card = $("#resolve-results");
        card.classList.remove("hidden");
        window._selectedPlatform = "";
        window._selectedUrl = "";

        const platforms = [
            { key: "tidal", name: "Tidal", url: data.tidal_url },
            { key: "spotify", name: "Spotify", url: data.spotify_url },
            { key: "amazon", name: "Amazon Music", url: data.amazon_url },
            { key: "qobuz", name: "Qobuz", available: data.qobuz },
            { key: "deezer", name: "Deezer", url: data.deezer_url },
            { key: "youtube", name: "YouTube Music", url: data.youtube_url, available: data.youtube },
            { key: "soundcloud", name: "SoundCloud", url: data.soundcloud_url },
        ];
        const isrc = data.isrc || "";
        const parsed = data.parsed || {};
        const title = data.title || parsed.title || "";
        const artist = data.artist || parsed.artist || "";
        const album = data.album || "";

        let html = _linkHead(data.cover_url, title || "Unknown track",
            [artist, [album, fmtDuration(data.duration_ms)].filter(Boolean).join(" · "), title ? "" : url]);
        if (data.metadata_error) {
            html += `<p class="text-danger">Metadata lookup failed: ${esc(data.metadata_error)}</p>`;
        }
        // Single track download button - use selected platform URL or fallbacks at click time
        // No downloader reads these links. For all others the pasted link is enough.
        const noDownload = ["monochrome", "slsknet"].includes(parsed.platform)
            || (parsed.platform === "qobuz" && !title);
        _resolvedTrackDownloadContext = {
            isrc,
            title,
            artist,
            album,
            coverUrl: data.cover_url || "",
            durationMs: data.duration_ms || 0,
            year: data.year || "",
            fallbackUrl: noDownload ? "" : url,
        };
        const source = (key, link, name, state = "") => `<label class="checkbox-label"><input type="radio" name="link-source" value="${key}" data-url="${esc(link || "")}" onchange="window._selectedPlatform=this.value;window._selectedUrl=this.dataset.url"${state}>${name}</label>`;
        const missing = platforms.filter((p) => !(p.url || p.available)).map((p) => p.name);
        html += `<fieldset class="source-list"><legend>Download from</legend>
            ${source("", "", "Best available", " checked")}
            ${platforms.filter((p) => p.url || p.available).map((p) => source(p.key, p.url, p.name)).join("")}
            ${data.apple_url ? source("apple", "", "Apple Music (track data only)", " disabled") : ""}
        </fieldset>
        ${missing.length ? `<p class="hint">Not found on ${missing.join(", ")}</p>` : ""}
        <div class="link-actions">
            ${previewBtn({ title, artist, album, isrc, duration_ms: data.duration_ms, url: parsed.platform === "spotify" ? data.spotify_url : "" })}
            <button type="button" class="btn-primary" onclick="window.sfDownloadResolvedTrack()">Download</button>
            ${_optionsBtn(title || "Track", "window.sfDownloadResolvedTrack(options)", "window._selectedPlatform||''")}
        </div>`;
        if (isrc) html += `<p class="hint">ISRC: ${esc(isrc)}</p>`;
        card.innerHTML = html;
    }

    window.sfDownloadResolvedTrack = function (options) {
        const ctx = _resolvedTrackDownloadContext || {};
        // The dialog can change the source. Then the pasted link is right, not the link of the radio button.
        const changed = options && options.source !== (window._selectedPlatform || "");
        const dlUrl = ((changed ? ctx.fallbackUrl || window._selectedUrl : window._selectedUrl || ctx.fallbackUrl) || "").trim();
        if (!dlUrl && !ctx.isrc) {
            toast("No downloadable source URL found for this track", "error");
            return;
        }
        window.sfDownload(
            dlUrl, ctx.isrc || "", ctx.title || "", ctx.artist || "", ctx.album || "",
            ctx.coverUrl || "", ctx.durationMs || 0, 0, 0, 0, ctx.year || "",
            window._selectedPlatform || "", options
        );
    };

    // ── Download ────────────────────────────────────────────
    window.sfDownload = async function (url, isrc, title, artist, album, cover, durationMs, trackNumber, totalTracks, discNumber, year, source, options, albumArtist) {
        try {
            const resp = await fetch("/api/download", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ url, isrc, title, artist, album, cover_url: cover, duration_ms: durationMs, track_number: trackNumber || 0, total_tracks: totalTracks || 0, disc_number: discNumber || 0, year: year || "", source: source || "", options, album_artist: albumArtist || "" }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast(`"${title || url || isrc}" added to queue`, "success");
            updateQueueBadge();
        } catch (e) {
            toast(e.message, "error");
        }
    };

    window.sfDownloadAlbum = async function (albumId, source, album, artist, coverUrl, options) {
        if (!albumId) {
            toast("Missing album id", "error");
            return;
        }
        try {
            const resp = await fetch("/api/download/album", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    album_id: albumId,
                    source,
                    album,
                    artist,
                    cover_url: coverUrl,
                    options,
                }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast(`Queued ${data.count || 0} album tracks`, "success");
            updateQueueBadge();
        } catch (e) {
            toast(e.message, "error");
        }
    };

    // ── Download options ────────────────────────────────────
    const OPTION_NAMES = ["source", "quality", "format", "resample", "lyrics", "cover", "details"];
    const OPTION_CHECKS = ["resample", "lyrics", "cover", "details"];
    let _lastOptions = null;   // remembered until the page is closed

    async function settingsOptions() {
        const resp = await fetch("/api/settings");
        if (!resp.ok) throw new Error("Could not load the settings");
        const s = await resp.json();
        return {
            source: "", quality: s.quality || "LOSSLESS", format: "original",
            resample: s.auto_resample !== false, lyrics: s.embed_lyrics !== false, cover: true, details: true,
        };
    }

    function readOptions() {
        return Object.fromEntries(OPTION_NAMES.map((name) =>
            [name, $(`#option-${name}`)[OPTION_CHECKS.includes(name) ? "checked" : "value"]]));
    }

    function fillOptions(options) {
        OPTION_NAMES.forEach((name) => {
            $(`#option-${name}`)[OPTION_CHECKS.includes(name) ? "checked" : "value"] = options[name];
        });
        updateOptionsSummary();
    }

    function updateOptionsSummary() {
        const o = readOptions();
        const mp3 = o.format === "mp3";
        $("#option-resample").disabled = mp3;
        const source = $("#option-source");
        const tags = [o.lyrics && "lyrics", o.cover && "cover art", o.details && "details"].filter(Boolean);
        const last = tags.pop();
        $("#options-summary").textContent = [
            { original: "Original format", mp3: "MP3" }[o.format],
            o.source ? `from ${source.options[source.selectedIndex].text}` : "automatic source",
            o.quality === "HI_RES" ? "Hi-Res where possible" : "",
            o.resample && !mp3 ? "FLAC files at 192 kHz" : "",
            last ? `with ${tags.length ? `${tags.join(", ")} and ` : ""}${last}` : "without new tags",
        ].filter(Boolean).join(", ");
    }

    /** Ask for the options of one download, then call start(options). */
    window.sfWithOptions = async function (title, start, source) {
        const modal = $("#options-modal");
        try {
            const options = _lastOptions || await settingsOptions();
            fillOptions(source === undefined ? options : { ...options, source });
        } catch (e) {
            toast(e.message, "error");
            return;
        }
        $("#options-subject").textContent = title || "";
        $("#options-download").onclick = () => {
            const options = readOptions();
            // A source that only came from the caller is not a choice for later downloads.
            _lastOptions = options.source === source ? { ...options, source: _lastOptions?.source || "" } : options;
            closeDialog(modal);
            start({ ...options });
        };
        openDialog(modal);
    };

    $("#options-modal").addEventListener("change", updateOptionsSummary);
    $("#options-reset").addEventListener("click", async () => {
        try {
            fillOptions(await settingsOptions());
        } catch (e) {
            toast(e.message, "error");
        }
    });
    $("#btn-close-options").addEventListener("click", () => closeDialog($("#options-modal")));
    $("#options-cancel").addEventListener("click", () => closeDialog($("#options-modal")));

    let _detailSeq = 0;   // a newer open makes older answers void
    window.sfOpenDetailModal = async function (kind, id, source, title, subtitle, coverUrl) {
        const seq = ++_detailSeq;
        const modal = $("#detail-modal");
        const coverEl = $("#detail-modal-cover");
        const titleEl = $("#detail-modal-title");
        const subtitleEl = $("#detail-modal-subtitle");
        const bodyEl = $("#detail-modal-body");

        titleEl.textContent = title || (kind === "album" ? "Album" : "Artist");
        subtitleEl.textContent = subtitle || "";
        coverEl.src = coverUrl || NO_COVER;
        coverEl.classList.toggle("round", kind === "artist");
        _stopPreview();
        bodyEl.innerHTML = '<p class="text-muted">Loading details...</p>';
        openDialog(modal);

        try {
            const qs = new URLSearchParams({ kind, id, source });
            const resp = await fetch(`/api/search/expand?${qs.toString()}`);
            const data = await resp.json();
            if (seq !== _detailSeq) return;
            if (data.error) throw new Error(data.error);
            const items = data.items || [];
            const args = [id, source, title, subtitle, coverUrl].map((v) => `'${escJs(v || "")}'`).join(",");
            bodyEl.innerHTML = (kind === "album" && items.length ? _collectionActions(items, title, "window.sfDownloadAlbum", args) : "")
                + renderExpandItems(kind, items, source);
        } catch (e) {
            if (seq !== _detailSeq) return;
            bodyEl.innerHTML = `<p class="text-danger">${esc(e.message)}</p>`;
            toast(e.message, "error");
        }
    };

    window.sfCloseDetailModal = function () {
        _stopPreview();
        closeDialog($("#detail-modal"));
    };

    function renderExpandItems(kind, items, source) {
        if (!items.length) {
            return '<p class="text-muted">No details available.</p>';
        }
        if (kind === "album") {
            return `<div class="expand-list">${items.map((t, i) => _renderAlbumTrackRow(t, t.track_number || i + 1)).join("")}</div>`;
        }

        return `<div class="expand-list">${items.map((al) => `
            <div class="expand-row">
                <span class="expand-index"></span>
                <span class="expand-main">${esc(al.title || "Untitled")}${al.release_date ? ` <span class="text-muted">(${esc(String(al.release_date).substring(0, 4))})</span>` : ""}</span>
                <span class="expand-time">${al.tracks_count ? esc(_plural(al.tracks_count, "track")) : ""}</span>
                <span class="expand-action">
                    <button class="btn-ghost" onclick="window.sfOpenDetailModal('album','${escJs(al.id || '')}','${escJs(al.source || source || 'qobuz')}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">View</button>
                    <button class="btn-ghost" onclick="window.sfDownloadAlbum('${escJs(al.id || '')}','${escJs(al.source || source || 'qobuz')}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">Download album</button>
                    ${_optionsBtn(al.title, `window.sfDownloadAlbum('${escJs(al.id || '')}','${escJs(al.source || source || 'qobuz')}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}',options)`)}
                </span>
            </div>
        `).join("")}</div>`;
    }

    // ── File lists (Library, Analysis, Convert) ─────────────
    const folders = {
        files: { input: "#files-path", list: "#files-list" },
        analysis: { input: "#analysis-path", list: "#analysis-files" },
        resample: { input: "#resample-dir", list: "#resample-files" },
    };
    // A load replaces the object, so a late answer for an older folder is dropped.
    const fileState = { files: {}, analysis: {}, resample: {} };

    for (const [page, { input, list }] of Object.entries(folders)) {
        $(input).addEventListener("keydown", (e) => {
            if (e.key === "Enter") loadFolder(page);
        });
        $(list).addEventListener("change", (e) => {
            if (e.target.classList.contains("file-check-all")) {
                $$(`${list} .file-check`).forEach((cb) => cb.checked = e.target.checked);
            } else if (e.target.classList.contains("file-check-folder")) {
                $$(`${list} .file-check`).forEach((cb) => {
                    if (folderOf(cb.value) === e.target.value) cb.checked = e.target.checked;
                });
            }
            updateSelection(page);
        });
    }

    // The download folder opens with its page. A selection is not thrown away.
    $$(".nav-tab").forEach((tab) => {
        tab.addEventListener("click", async () => {
            const page = tab.dataset.page;
            if (!folders[page] || (getSelectedFiles(page).length && !fileState[page].stale)) return;
            await fillDownloadDir();
            reopenFolder(page);
        });
    });

    $("#btn-load-files").addEventListener("click", () => loadFolder("files"));
    $("#btn-load-analysis").addEventListener("click", () => loadFolder("analysis"));
    $("#btn-load-resample").addEventListener("click", () => loadFolder("resample"));
    $("#btn-search-files").addEventListener("click", searchFiles);
    $("#btn-clear-files-search").addEventListener("click", clearFilesSearch);
    $("#btn-rename-files").addEventListener("click", openRename);
    $("#btn-preview-rename").addEventListener("click", previewRename);
    $("#btn-rename").addEventListener("click", doRename);
    $("#btn-close-rename").addEventListener("click", () => closeDialog($("#rename-modal")));
    $("#btn-close-file").addEventListener("click", () => closeDialog($("#file-modal")));
    $("#btn-delete-files").addEventListener("click", deleteSelectedFiles);
    $("#btn-analyze-files").addEventListener("click", () => openWith("analysis"));
    $("#btn-convert-files").addEventListener("click", () => openWith("resample"));

    let _renameTimer = 0;
    $("#rename-format").addEventListener("input", () => {
        $("#btn-rename").disabled = true;
        clearTimeout(_renameTimer);
        _renameTimer = setTimeout(previewRename, 400);
    });

    const FILE_SEARCH_FIELDS = { q: "#files-search-q", title: "#files-search-title", artist: "#files-search-artist", album: "#files-search-album", year: "#files-search-year" };
    Object.values(FILE_SEARCH_FIELDS).forEach((selector) => {
        $(selector).addEventListener("keydown", (e) => {
            if (e.key === "Enter") searchFiles();
        });
    });

    function searchFiles() {
        const criteria = {};
        for (const [key, selector] of Object.entries(FILE_SEARCH_FIELDS)) {
            const value = $(selector).value.trim();
            if (value) criteria[key] = value;
        }
        loadFolder("files", Object.keys(criteria).length ? criteria : null);
    }

    function clearFilesSearch() {
        Object.values(FILE_SEARCH_FIELDS).forEach((selector) => $(selector).value = "");
        loadFolder("files");
    }

    // A deletion can remove the opened folder too. Then the download folder opens.
    async function reopenFolder(page) {
        const { criteria } = fileState[page];
        await loadFolder(page, criteria);
        if (!fileState[page].gone) return;
        $(folders[page].input).value = "";
        await fillDownloadDir();
        await loadFolder(page, criteria);
    }

    async function loadFolder(page, criteria = null) {
        const path = $(folders[page].input).value.trim();
        if (!path) return;
        _unwatchSentinel(`${page}-sentinel`);
        fileState[page] = { path, criteria, files: [], offset: 0, hasMore: false, loading: false };
        $(folders[page].list).innerHTML = '<div class="loading"><div class="spinner"></div><span>Opening folder...</span></div>';
        updateSelection(page);
        await loadFolderPage(page);
    }

    async function loadFolderPage(page) {
        const state = fileState[page];
        if (state.loading) return;
        state.loading = true;
        const first = !state.offset;
        try {
            const params = new URLSearchParams({ path: state.path, offset: String(state.offset), limit: "50", ...state.criteria });
            const resp = await fetch(`/api/files/${state.criteria ? "search" : "audio"}?${params}`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            if (page === "resample") await addAudioInfo(files);
            if (fileState[page] !== state) return;
            state.offset += files.length;
            state.hasMore = data.has_more;
            state.library = data.library;
            showFiles(page, files, { append: !first });
        } catch (e) {
            if (fileState[page] !== state) return;
            state.gone = first && e.message.startsWith("Directory not found");
            if (first) $(folders[page].list).innerHTML = emptyState("Cannot open this folder", e.message);
            else toast(e.message, "error");
        } finally {
            state.loading = false;
        }
    }

    // Sample rate and bit depth are extra: the list shows without them.
    async function addAudioInfo(files) {
        if (!files.length) return;
        try {
            const resp = await fetch("/api/resample/info", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ paths: files.map((f) => f.path) }),
            });
            const byPath = new Map((await resp.json()).map((i) => [i.path, i]));
            files.forEach((f) => Object.assign(f, byPath.get(f.path)));
        } catch (e) { /* ignore */ }
    }

    function showFiles(page, files, { append = false, checked = false } = {}) {
        const state = fileState[page];
        const list = $(folders[page].list);
        const sentinel = `${page}-sentinel`;
        state.files.push(...files);
        _unwatchSentinel(sentinel);
        $(`#${sentinel}`)?.remove();
        const rows = files.map((f) => {
            let header = "";
            // The songs of a folder follow each other, also over two pages of the list.
            if (page === "files" && folderOf(f.path) !== state.folder) {
                state.folder = folderOf(f.path);
                header = renderFolderRow(state.folder, state.path, state.library);
            }
            return header + renderFileRow(f, page, checked);
        }).join("");
        if (append) {
            list.insertAdjacentHTML("beforeend", rows);
        } else if (files.length) {
            list.innerHTML = `<div class="file-row file-select-all">
                <label class="checkbox-label"><input type="checkbox" class="file-check-all"${checked ? " checked" : ""}> Select all</label>
            </div>${rows}`;
        } else {
            list.innerHTML = state.criteria
                ? emptyState("No files match", "Change the search or select Clear.")
                : emptyState("No audio files in this folder", "FLAC, Opus, MP3 and M4A files show here.");
        }
        if (state.hasMore) {
            list.insertAdjacentHTML("beforeend", `<div id="${sentinel}" class="load-sentinel">Loading more...</div>`);
            _watchSentinel(sentinel, () => loadFolderPage(page));
        }
        updateSelection(page);
    }

    function emptyState(title, hint) {
        return `<div class="empty-state"><p class="empty-title">${esc(title)}</p><p class="hint">${esc(hint)}</p></div>`;
    }

    function fileFormat(name) {
        const ext = String(name || "").split(".").pop().toLowerCase();
        return { flac: "FLAC", opus: "Opus", mp3: "MP3", m4a: "M4A" }[ext] || ext.toUpperCase();
    }

    function renderFileMetaSummary(file) {
        const m = file.metadata || {};
        const parts = [m.artist, m.album].filter(Boolean).map((v) => esc(v));
        if (Number(file.sample_rate)) parts.push(`${Number(file.sample_rate) / 1000} kHz`);
        if (Number(file.bits_per_sample)) parts.push(`${Number(file.bits_per_sample)}-bit`);
        if (Array.isArray(file.matched_fields) && file.matched_fields.length) {
            parts.push(`<span class="file-match-fields">Matched: ${esc(file.matched_fields.join(", "))}</span>`);
        }
        return parts.length ? `<span class="file-meta-line">${parts.join(" · ")}</span>` : "";
    }

    function renderFileRow(file, page = "files", checked = false) {
        const title = file.metadata?.title;
        const details = page === "files"
            ? `<button type="button" class="icon-btn" title="Details" aria-label="Details of ${esc(file.name)}" onclick="window.sfShowFileMeta('${escJs(file.path)}')"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></svg></button>`
            : "";
        const play = page === "files"
            ? playBtn(title || file.name, `window.sfPlayFile('${escJs(file.path)}')`)
            : "";
        return `
            <div class="file-row">
                ${play}
                <label class="checkbox-label file-pick" title="${esc(file.path)}">
                    <input type="checkbox" class="file-check" value="${esc(file.path)}"${checked ? " checked" : ""}>
                    <span class="file-name-wrap">
                        <span class="file-name${title ? "" : " file-full"}">${esc(title || file.name)}</span>
                        ${renderFileMetaSummary(file)}
                        ${title ? `<span class="file-base">${esc(file.name)}</span>` : ""}
                    </span>
                </label>
                <span class="file-size">${fileFormat(esc(file.name))}<span class="file-dot"> · </span><span class="file-bytes">${fmtSize(file.size)}</span></span>
                ${details}
            </div>
        `;
    }

    // A backslash is a separator only in a Windows path. Elsewhere it can be part of a name.
    function folderOf(path) {
        return path.replace(path.startsWith("/") ? /\/+[^/]*$/ : /[\\/]+[^\\/]*$/, "");
    }

    function pathParts(path) {
        return path.split(path.startsWith("/") ? /\/+/ : /[\\/]+/).filter(Boolean);
    }

    function renderFolderRow(folder, opened, library) {
        const parts = pathParts(folder), top = pathParts(opened), root = pathParts(library || "");
        const name = parts.slice(top.length).join(" / ") || top[top.length - 1] || folder;
        const inLibrary = root.length && parts.length > root.length && root.every((part, i) => parts[i] === part);
        const button = inLibrary
            ? `<button type="button" class="btn-quiet" aria-label="Delete album ${esc(name)}" onclick="window.sfDeleteAlbum('${escJs(folder)}')">Delete album</button>`
            : "";
        return `
            <div class="file-row file-folder">
                <label class="checkbox-label file-pick" title="${esc(folder)}">
                    <input type="checkbox" class="file-check-folder" value="${esc(folder)}">
                    <span class="file-name">${esc(name)}</span>
                </label>
                ${button}
            </div>
        `;
    }

    function getSelectedFiles(page = "files") {
        return [...$$(`${folders[page].list} .file-check:checked`)].map((cb) => cb.value);
    }

    function updateSelection(page) {
        const count = getSelectedFiles(page).length;
        const all = $(`${folders[page].list} .file-check-all`);
        if (all) {
            const total = $$(`${folders[page].list} .file-check`).length;
            all.checked = count > 0 && count === total;
            all.indeterminate = count > 0 && count < total;
        }
        const folderBoxes = [...$$(`${folders[page].list} .file-check-folder`)];
        if (folderBoxes.length) {
            const inFolder = new Map();
            $$(`${folders[page].list} .file-check`).forEach((cb) => {
                const folder = folderOf(cb.value);
                if (!inFolder.has(folder)) inFolder.set(folder, []);
                inFolder.get(folder).push(cb.checked);
            });
            folderBoxes.forEach((box) => {
                const rows = inFolder.get(box.value) || [];
                box.checked = rows.length > 0 && rows.every(Boolean);
                box.indeterminate = !box.checked && rows.some(Boolean);
            });
        }
        const text = `${count} selected`;
        if (page === "files") {
            $("#files-actions").classList.toggle("hidden", !count);
            $("#files-selected").textContent = text;
        } else if (page === "analysis") {
            $("#analysis-selected").textContent = text;
            $("#btn-analyze-selected").disabled = !count || $("#btn-analyze-selected").ariaBusy === "true";
        } else {
            $("#resample-selected").textContent = text;
            const format = $("#resample-rate").value || $("#resample-bits").value;
            $("#btn-resample").disabled = !count || !format || $("#btn-resample").ariaBusy === "true";
            $("#btn-schedule-resample").disabled = !count || !format;
        }
    }

    // Files changed on disk: these pages load again when opened, also with a selection.
    function markStale(...pages) {
        pages.forEach((page) => fileState[page].stale = true);
    }

    // Open Analysis or Convert with the files selected in the Library.
    async function openWith(page) {
        const selected = new Set(getSelectedFiles());
        const files = fileState.files.files.filter((f) => selected.has(f.path)).map((f) => ({ ...f }));
        if (page === "resample") await addAudioInfo(files);
        _unwatchSentinel(`${page}-sentinel`);
        $(folders[page].input).value = fileState.files.path;
        fileState[page] = { path: fileState.files.path, criteria: null, files: [], offset: 0, hasMore: false, loading: false };
        showFiles(page, files, { checked: true });
        $(`.nav-tab[data-page="${page}"]`).click();
    }

    window.sfShowFileMeta = async function (path) {
        try {
            const resp = await fetch("/api/files/metadata", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ path }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const rows = [["Title", data.title], ["Artist", data.artist], ["Album", data.album], ["Track", data.track_number],
                ["Disc", data.disc_number], ["Year", data.year], ["File", path]];
            $("#file-detail").innerHTML = `<dl class="file-facts">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v || "-")}</dd>`).join("")}</dl>`;
            openDialog($("#file-modal"));
        } catch (e) {
            toast(e.message, "error");
        }
    };

    function openRename() {
        $("#rename-preview").innerHTML = "";
        $("#btn-rename").disabled = true;
        openDialog($("#rename-modal"));
        previewRename();
    }

    async function previewRename() {
        const selected = getSelectedFiles();
        if (!selected.length) return;
        const fmt = $("#rename-format").value.trim();
        try {
            const resp = await fetch("/api/files/rename/preview", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, format: fmt }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            if (fmt !== $("#rename-format").value.trim()) return;
            $("#rename-preview").innerHTML = '<table class="rename-table"><thead><tr><th>Current name</th><th>New name</th></tr></thead><tbody>' +
                data.map((p) => `<tr><td>${esc(p.old_name)}</td><td>${p.error ? '<span class="text-danger">' + esc(p.error) + '</span>' : esc(p.new_name)}</td></tr>`).join("") +
                "</tbody></table>";
            $("#btn-rename").disabled = !data.some((p) => !p.error);
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function doRename() {
        const selected = getSelectedFiles();
        if (!selected.length) return;
        const fmt = $("#rename-format").value.trim();
        $("#btn-rename").disabled = true;
        try {
            const resp = await fetch("/api/files/rename", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, format: fmt }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const success = data.filter((r) => r.success).length;
            const failed = data.find((r) => r.error);
            closeDialog($("#rename-modal"));
            toast(`Renamed ${success} of ${data.length} files${failed ? `. ${failed.error}` : ""}`, failed ? "error" : "success");
            reloadChangedFiles();
        } catch (e) {
            toast(e.message, "error");
        }
    }

    // The reload hides the button that had the focus, so the list takes it.
    function reloadChangedFiles() {
        markStale("analysis", "resample");
        reopenFolder("files");
        $("#files-list").focus({ preventScroll: true });
    }

    // A reload goes back to the top of the list, which is far away in a large library.
    function dropFolder(folder) {
        const state = fileState.files;
        const files = state.files.filter((f) => folderOf(f.path) !== folder);
        // An empty list needs its message. A page that loads now has the old offset.
        if (!files.length || state.loading) return false;
        $$("#files-list .file-check-folder, #files-list .file-check").forEach((box) => {
            const of = box.classList.contains("file-check-folder") ? box.value : folderOf(box.value);
            if (of === folder) box.closest(".file-row").remove();
        });
        state.offset -= state.files.length - files.length;
        state.files = files;
        if (state.folder === folder) state.folder = "";
        markStale("analysis", "resample");
        updateSelection("files");
        $("#files-list").focus({ preventScroll: true });
        return true;
    }

    let _deletingAlbum = false;
    window.sfDeleteAlbum = async function (path) {
        // The dialog waits for the server. A second click must not change it to another album.
        if (_deletingAlbum) return;
        _deletingAlbum = true;
        try {
            const info = await (await fetch(`/api/files/album?${new URLSearchParams({ path })}`)).json();
            if (info.error) throw new Error(info.error);
            if (_dialogs.length) return; // it opened while the server was busy
            let other = "";
            if (info.others.length) {
                const names = info.others.slice(0, 3).join(", ");
                const more = info.others.length > 3 ? ` and ${info.others.length - 3} more` : "";
                other = ` and ${_plural(info.others.length, "other file")} (${names}${more})`;
            }
            if (!await confirmAction({
                title: `Delete "${info.name}"?`,
                text: `This removes ${_plural(info.songs.length, "song")}${other} from the disk. You cannot undo it.${info.folders ? " Its subfolders stay." : ""}`,
                action: "Delete album",
            })) return;
            const state = fileState.files, { offset, hasMore } = state;
            const resp = await fetch("/api/files/album/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ path, files: [...info.songs, ...info.others] }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            if (data.errors.length) toast(`Could not delete ${_plural(data.errors.length, "file")}. ${data.errors[0].error}`, "error");
            else toast(`Deleted "${info.name}"`, "success");
            // Songs that stay, or a page that came during the deletion, need the new list.
            const same = !data.errors.length && !data.kept && fileState.files === state
                && state.offset === offset && state.hasMore === hasMore;
            if (!same || !dropFolder(path)) reloadChangedFiles();
        } catch (e) {
            toast(e.message, "error");
        } finally {
            _deletingAlbum = false;
        }
    };

    async function deleteSelectedFiles() {
        const selected = getSelectedFiles();
        const count = selected.length;
        if (!count) return;
        const noun = `${count} file${count > 1 ? "s" : ""}`;
        if (!await confirmAction({ title: `Delete ${noun}?`, text: `This removes ${count > 1 ? "them" : "it"} from the disk. You cannot undo it.`, action: `Delete ${noun}` })) return;

        try {
            const resp = await fetch("/api/files/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const success = data.filter((r) => r.success).length;
            toast(`Deleted ${success} of ${data.length} files`, success === data.length ? "success" : "error");
            reloadChangedFiles();
        } catch (e) {
            toast(e.message, "error");
        }
    }

    // ── Analysis ────────────────────────────────────────────
    $("#btn-analyze-selected").addEventListener("click", analyzeSelectedFiles);

    async function analyzeSelectedFiles() {
        const selected = getSelectedFiles("analysis");
        if (!selected.length) return;
        const button = $("#btn-analyze-selected");
        button.disabled = true;
        button.ariaBusy = "true";
        button.textContent = "Analyzing...";
        try {
            const resp = await fetch("/api/analysis/batch", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ paths: selected }),
            });
            const results = await resp.json();
            if (results.error) throw new Error(results.error);
            renderAnalysisResults(results);
            $("#analysis-results").scrollIntoView({ block: "nearest" });
        } catch (e) {
            toast(e.message, "error");
        } finally {
            button.textContent = "Analyze";
            button.ariaBusy = "false";
            updateSelection("analysis");
        }
    }

    // Each cell carries its column name: on the phone a row becomes a card.
    function resultTable(columns, rows) {
        return `<table class="rename-table result-table"><thead><tr>${columns.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>` +
            rows.map((cells) => `<tr>${cells.map((cell, i) => {
                // A short row is a file with its error in place of the values.
                const error = cells.length < columns.length && i;
                return `<td data-label="${error ? "Error" : columns[i]}"${error ? ` colspan="${columns.length - i}"` : ""}><span>${cell}</span></td>`;
            }).join("")}</tr>`).join("") +
            "</tbody></table>";
    }

    function renderAnalysisResults(results) {
        const channels = (n) => ({ 1: "Mono", 2: "Stereo" }[n] || esc(n || "-"));
        $("#analysis-results").innerHTML = '<h3 class="section-title">Results</h3>' + resultTable(
            ["File", "Codec", "Sample rate", "Bit depth", "Channels", "Duration", "Size"],
            results.map((r) => r.error
                ? [esc(String(r.file_path || "").split("/").pop()), `<span class="text-danger">${esc(r.error)}</span>`]
                : [
                    esc(r.file_name),
                    r.codec ? esc(fileFormat(r.codec)) : "-",
                    Number(r.sample_rate) ? `${Number(r.sample_rate) / 1000} kHz` : "-",
                    Number(r.bits_per_sample) ? `${Number(r.bits_per_sample)}-bit` : "-",
                    channels(r.channels),
                    fmtDuration(jsNum(r.duration) * 1000) || "-",
                    fmtSize(jsNum(r.file_size)),
                ]));
    }

    // ── Resample ────────────────────────────────────────────
    $("#btn-resample").addEventListener("click", doResample);
    $("#btn-schedule-resample").addEventListener("click", scheduleResample);
    $("#resample-rate").addEventListener("change", () => updateSelection("resample"));
    $("#resample-bits").addEventListener("change", () => updateSelection("resample"));

    async function doResample() {
        const selected = getSelectedFiles("resample");
        const rate = $("#resample-rate").value;
        const bits = $("#resample-bits").value;
        const deleteOriginal = $("#resample-delete-original").checked;
        if (!selected.length || (!rate && !bits)) return;
        const noun = `${selected.length} file${selected.length > 1 ? "s" : ""}`;
        if (deleteOriginal && !await confirmAction({
            title: "Delete the originals?",
            text: `${noun} will be converted. Each original is deleted after its conversion succeeds. You cannot undo this.`,
            action: "Convert and delete",
        })) return;
        const button = $("#btn-resample");
        button.disabled = true;
        button.ariaBusy = "true";
        button.textContent = "Converting...";
        try {
            const resp = await fetch("/api/resample", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, sample_rate: rate, bit_depth: bits, delete_original: deleteOriginal }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            renderResampleResults(data);
            if (data.some((r) => r.original_deleted)) {
                markStale("files", "analysis");
                await loadFolder("resample");
            }
        } catch (e) {
            toast(e.message, "error");
        } finally {
            button.textContent = "Convert";
            button.ariaBusy = "false";
            updateSelection("resample");
        }
    }

    function renderResampleResults(results) {
        const skipped = {
            already_in_resampled_folder: "It is already in the folder for this format",
            output_already_exists: "The converted file already exists",
            already_target_format: "It already has this format",
        };
        const outcome = (r) => {
            if (r.success) {
                return `<span class="badge badge-success">Converted</span>${r.original_deleted ? " Original deleted" : ""}`
                    + (r.delete_error ? ` <span class="text-danger">Original not deleted: ${esc(r.delete_error)}</span>` : "");
            }
            if (r.skipped) return `<span class="badge badge-warning">Skipped</span> ${esc(skipped[r.skip_reason] || r.skip_reason)}`;
            return `<span class="badge badge-danger">Failed</span> ${esc(r.error)}`;
        };
        const done = results.filter((r) => r.success).length;
        const el = $("#resample-result");
        el.classList.remove("hidden");
        el.innerHTML = `<h3 class="section-title">Converted ${done} of ${results.length} files</h3>` + resultTable(
            ["File", "Result"],
            results.map((r) => [esc(String(r.input_file || "").split("/").pop()), outcome(r)]));
    }

    async function scheduleResample() {
        const selected = getSelectedFiles("resample");
        const rate = $("#resample-rate").value;
        const bits = $("#resample-bits").value;
        const runAt = $("#resample-schedule-at").value;
        const name = $("#resample-schedule-name").value.trim() || "Scheduled conversion";
        if (!selected.length || (!rate && !bits)) return;
        if (!runAt) { toast("Choose a start time", "error"); return; }

        try {
            const resp = await fetch("/api/resample/schedule", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, sample_rate: rate, bit_depth: bits, run_at: runAt, name }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error === "run_at must be in the future" ? "The start time must be in the future" : data.error);
            toast("Conversion scheduled", "success");
            $("#resample-schedule-name").value = "";
            await refreshResampleSchedules();
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function refreshResampleSchedules() {
        try {
            const resp = await fetch("/api/resample/schedule");
            const jobs = await resp.json();
            scheduledResampleJobs = jobs;
            renderResampleSchedules();
        } catch (e) {
            // ignore silently
        }
    }

    function renderResampleSchedules() {
        const el = $("#resample-schedules");
        if (!el) return;
        if (!scheduledResampleJobs.length) {
            el.innerHTML = '<p class="hint">No scheduled conversions.</p>';
            return;
        }
        const states = { scheduled: "Scheduled", queued: "Starting", running: "Running", completed: "Done", failed: "Failed" };
        el.innerHTML = scheduledResampleJobs.map((j) => {
            const when = j.run_at ? new Date(j.run_at * 1000).toLocaleString() : "-";
            const count = jsNum((j.files || []).length);
            return `<div class="schedule-row">
                <div class="schedule-main">
                    <div class="track-title">${esc(j.name || "Scheduled conversion")}</div>
                    <div class="track-meta"><span>${esc(states[j.status] || j.status || "Scheduled")}</span> <span>${esc(when)}</span> <span>${count} file${count === 1 ? "" : "s"}</span></div>
                    ${j.error ? `<div class="text-danger">${esc(j.error)}</div>` : ""}
                </div>
                <div class="track-actions">
                    ${j.status === "running" ? "" : `<button class="btn-ghost" aria-label="Delete ${esc(j.name || "scheduled conversion")}" onclick="window.sfDeleteScheduledResample('${escJs(j.id)}')">Delete</button>`}
                </div>
            </div>`;
        }).join("");
    }

    window.sfDeleteScheduledResample = async function (jobId) {
        try {
            const resp = await fetch(`/api/resample/schedule/${encodeURIComponent(jobId)}`, { method: "DELETE" });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast("Schedule deleted", "success");
            await refreshResampleSchedules();
        } catch (e) {
            toast(e.message, "error");
        }
    };

    // ── History ─────────────────────────────────────────────
    $("#btn-clear-history").addEventListener("click", clearHistory);

    async function clearHistory() {
        if (!await confirmAction({ title: "Clear history?", text: "Your files stay on the disk.", action: "Clear history" })) return;
        try {
            await fetch("/api/history/downloads/clear", { method: "POST" });
            await fetch("/api/history/operations/clear", { method: "POST" });
        } catch (e) {
            toast(e.message, "error");
        }
        loadHistory();
    }

    // The stored quality is the setting, not the file, so no bit depth.
    function historyFormat(item) {
        return fileFormat(item.format || item.path);
    }

    async function loadHistory() {
        try {
            const [downloadsResp, opsResp] = await Promise.all([
                fetch("/api/history/downloads"),
                fetch("/api/history/operations"),
            ]);
            const downloads = await downloadsResp.json();
            const operations = await opsResp.json();

            const allItems = [
                ...downloads.map(d => ({ ...d, _type: "download" })),
                ...operations.map(o => ({ ...o, _type: "operation" })),
            ].sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));

            const el = $("#history-list");
            $("#btn-clear-history").disabled = !allItems.length;
            if (!allItems.length) {
                el.innerHTML = emptyState("No history yet", "Downloads and file changes show here.");
                return;
            }
            const names = { analyze: "Analyzed", resample: "Converted", resample_scheduled: "Converted on schedule", rename: "Renamed", delete: "Deleted" };
            const date = (h) => h.timestamp ? `<span>${esc(fmtDate(h.timestamp))}</span>` : "";
            el.innerHTML = allItems.map((h) => {
                if (h._type === "operation") {
                    const count = JSON.parse(h.files || "[]").length;
                    return `<div class="track-row">
                        <div class="track-info">
                            <div class="track-title">${esc(names[h.operation] || h.operation)} ${esc(String(count))} file${count !== 1 ? "s" : ""}</div>
                            <div class="track-meta">${date(h)}${h.details ? `<span>${esc(h.details)}</span>` : ""}</div>
                        </div>
                    </div>`;
                }
                return `<div class="track-row">
                    <img class="track-cover" src="${esc(h.cover_url || '')}" alt=""
                         onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect fill=%22%23291c15%22 width=%2248%22 height=%2248%22/></svg>'">
                    <div class="track-info">
                        <div class="track-title">${esc(h.title || h.url || "Unknown")}</div>
                        <div class="track-artist">${esc(h.artist)}</div>
                        <div class="track-meta">${date(h)}<span>${esc(historyFormat(h))}</span>${h.source ? `<span>from ${esc(h.source)}</span>` : ""}${h.path ? `<span title="${esc(h.path)}">${esc(String(h.path).split("/").pop())}</span>` : ""}</div>
                    </div>
                </div>`;
            }).join("");
        } catch (e) { /* ignore */ }
    }

    // ── Start page ──────────────────────────────────────────
    // The history is newest first. The page shows each album one time.
    function renderRecent(downloads) {
        const groups = [];
        for (const item of downloads) {
            const { album, title, cover_url: cover } = item;
            const artist = item.artist || "";
            if (!album && !title) continue;
            // The tracks of one album can have different guest artists. Then the cover is the same.
            const group = groups.find((g) => (album ? g.album === album : !g.album && g.title === title)
                && (g.artists.includes(artist) || (cover && g.cover === cover)));
            if (group) {
                group.artists.push(artist);
                group.items.push(item);
            } else groups.push({ album, title, cover, artists: [artist], items: [item] });
        }
        $("#empty-hint").classList.toggle("hidden", groups.length > 0);
        $("#recent").classList.toggle("hidden", !groups.length);
        _recent = groups;
        $("#recent-list").innerHTML = groups.slice(0, 12).map(({ album, title, cover, artists, items }, index) => {
            const name = album || title;
            const known = artists.filter(Boolean);
            const main = known.reduce((a, b) => (b.length < a.length ? b : a), known[0] || "");
            const various = !known.every((a) => a.includes(main));
            const artist = various ? "Various artists" : main;
            const label = `Show ${name}${artist ? ` by ${artist}` : ""} in the Library`;
            return `<div class="recent-item">
                <button type="button" class="recent-open" aria-label="${esc(label)}" onclick="window.sfShowInLibrary('${escJs(various ? "" : main)}','${escJs(album)}','${escJs(title)}')">
                    <span class="sleeve">${coverImg(cover)}</span>
                    <span class="recent-name">${esc(name)}</span>
                    <span class="recent-artist">${esc(artist)}</span>
                </button>
                ${items.some((item) => item.path) ? playBtn(name, `window.sfPlayRecent(${index})`) : ""}
            </div>`;
        }).join("");
    }

    async function loadRecent() {
        let downloads = [];
        try {
            const data = await (await fetch("/api/history/downloads?existing=1")).json();
            if (Array.isArray(data)) downloads = data;
        } catch (e) { /* the hint shows */ }
        renderRecent(downloads);
    }

    // The record sleeves follow the mouse.
    const canTilt = window.matchMedia?.("(hover: hover) and (prefers-reduced-motion: no-preference)");
    if (canTilt) {
        const list = $("#recent-list");
        list.addEventListener("pointermove", (e) => {
            if (!canTilt.matches) return;
            const item = e.target.closest(".recent-item");
            const sleeve = item?.querySelector(".sleeve");
            if (!sleeve) return;
            const box = item.getBoundingClientRect();
            sleeve.style.setProperty("--ry", `${((e.clientX - box.left) / box.width - .5) * 26}deg`);
            sleeve.style.setProperty("--rx", `${(.5 - (e.clientY - box.top) / box.width) * 18}deg`);
        });
        list.addEventListener("pointerout", (e) => {
            const item = e.target.closest(".recent-item");
            if (!item || item.contains(e.relatedTarget)) return;
            for (const name of ["--rx", "--ry"]) item.querySelector(".sleeve").style.removeProperty(name);
        });
    }

    const openLibrary = () => {
        $('.nav-tab[data-page="files"]').click();
        window.scrollTo(0, 0);
        $("#files-list").focus();
    };
    // "stale" loads the list again, also over a selection.
    function setLibraryFilters(criteria) {
        for (const [key, selector] of Object.entries(FILE_SEARCH_FIELDS)) $(selector).value = criteria[key] || "";
        const used = Object.entries(criteria).filter(([, value]) => value);
        fileState.files = { criteria: used.length ? Object.fromEntries(used) : null, stale: true };
    }
    $("#btn-open-library").addEventListener("click", () => {
        if (fileState.files.criteria) setLibraryFilters({});
        openLibrary();
    });
    $('.nav-tab[data-page="search"]').addEventListener("click", () => {
        if (!empty.classList.contains("hidden")) loadRecent();
    });

    window.sfShowInLibrary = function (artist, album, title) {
        setLibraryFilters(album ? { artist, album } : { artist, title });
        $("#files-search-album").closest("details").open = true; // the filled fields must be in view
        $("#files-path").value = ""; // the download folder
        openLibrary();
    };

    // ── Queue Modal ─────────────────────────────────────────
    $("#btn-queue").addEventListener("click", async () => {
        openDialog(queueModal);
        await refreshQueue();
    });
    $("#btn-close-queue").addEventListener("click", () => closeDialog(queueModal));

    $("#btn-clear-queue").addEventListener("click", async () => {
        await fetch("/api/queue/clear", { method: "POST" });
        await refreshQueue();
    });

    $("#btn-stop-all-queue").addEventListener("click", async () => {
        await fetch("/api/queue/cancel-all", { method: "POST" });
        await refreshQueue();
    });

    window._sfCancelTask = async function(taskId) {
        await fetch(`/api/queue/cancel/${encodeURIComponent(taskId)}`, { method: "POST" });
        await refreshQueue();
    };

    window._sfRetryTask = async function(taskId) {
        await fetch(`/api/queue/retry/${encodeURIComponent(taskId)}`, { method: "POST" });
        await refreshQueue();
    };

    async function refreshQueue() {
        try {
            const resp = await fetch("/api/queue");
            queueData = await resp.json();
            renderQueue();
            await refreshProviderHealth();
        } catch (e) { /* ignore */ }
    }

    async function refreshProviderHealth() {
        try {
            const resp = await fetch("/api/providers/health");
            const providers = await resp.json();
            renderProviderHealth(providers);
        } catch (e) { /* ignore */ }
    }

    function renderProviderHealth(providers) {
        const panel = $("#provider-health");
        const list = $("#provider-health-list");
        if (!panel || !list) return;

        const paused = (providers || []).filter((provider) => provider.status === "cooldown");
        panel.classList.toggle("hidden", !paused.length);
        list.innerHTML = paused.length ? "Paused: " + paused.map((provider) =>
            `<span title="${esc(provider.last_error || "")}">${esc(provider.name)} for ${formatRetryAfter(provider.retry_after_seconds || 0)}</span>`
        ).join(", ") : "";
    }

    function formatRetryAfter(totalSeconds) {
        if (totalSeconds < 60) return `${jsNum(totalSeconds)} s`;
        return `${jsNum(Math.ceil(totalSeconds / 60))} min`;
    }

    // Order in the list: 0 active, 1 waiting, 2 failed, 3 finished.
    function queueGroup(t) {
        return { queued: 1, failed: 2, completed: 3, cancelled: 3 }[t.status] || 0;
    }

    function renderQueue() {
        const list = $("#queue-list");
        const counts = [0, 0, 0, 0];
        queueData.forEach((t) => counts[queueGroup(t)]++);
        $("#queue-summary").textContent = ["active", "waiting", "failed", "finished"]
            .map((word, i) => counts[i] ? `${counts[i]} ${word}` : "").filter(Boolean).join(", ");
        // A failed download with a planned retry can still be stopped, and stays on "Clear finished".
        $("#btn-stop-all-queue").disabled = !queueData.some((t) => queueGroup(t) < 2 || t.retry_at);
        $("#btn-clear-queue").disabled = !queueData.some((t) => queueGroup(t) >= 2 && !t.retry_at);
        if (!queueData.length) {
            list.innerHTML = '<p class="empty-queue">No downloads yet</p>';
            return;
        }
        patchQueue(list, [...queueData].sort((a, b) => queueGroup(a) - queueGroup(b)).map(queueRow).join(""));
    }

    // The text that the server gives a download that found its song in the library.
    const IN_LIBRARY = "Already in your library";

    function queueRow(t) {
        const title = esc(t.title || t.url || t.isrc);
        // The server joins one reason for each source with "; ".
        const reasons = t.error && ["failed", "downloading"].includes(t.status) ? String(t.error).split("; ") : [];
        // A completed download can carry a note, for example a failed MP3 conversion with the ffmpeg text.
        const note = t.status === "completed" && t.error && t.error !== IN_LIBRARY ? String(t.error) : "";
        const short = note.replace(/\s+/g, " ");
        const button = (action, label, extra, icon) =>
            `<button type="button" class="btn-stop-task${extra}" title="${label}" aria-label="${label}: ${title}" onclick="window.${action}('${escJs(t.id)}')"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icon}</svg></button>`;
        return `
            <div class="queue-item status-${esc(t.status)}" data-id="${esc(t.id)}">
                <img class="queue-cover" src="${esc(t.cover_url || '')}" alt=""
                     onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2240%22 height=%2240%22><rect fill=%22%23291c15%22 width=%2240%22 height=%2240%22/></svg>'">
                <div class="queue-info">
                    <div class="queue-title" title="${title}">${title}</div>
                    <div class="queue-status">${esc(statusText(t))}</div>
                    ${reasons.map((r) => `<div class="queue-reason">${esc(r)}</div>`).join("")}
                    ${note ? `<div class="queue-reason queue-warning" title="${esc(note)}">${esc(short.length > 120 ? short.slice(0, 120) + "..." : short)}</div>` : ""}
                    ${t.status === "downloading" ? `<progress class="queue-progress" max="100" value="${jsNum(t.progress)}" aria-label="Downloaded"></progress>` : ""}
                    ${t.status === "completed" && t.output_path ? `<div class="queue-path" title="${esc(t.output_path)}">${esc(String(t.output_path).split("/").pop())}</div>` : ""}
                </div>
                <div class="queue-buttons">
                    ${t.status === "completed" && t.output_path ? playBtn(t.title || t.url || t.isrc, `window.sfPlayTask('${escJs(t.id)}')`) : ""}
                    ${["failed", "cancelled"].includes(t.status) ? button("_sfRetryTask", "Try again", " btn-retry-task", '<path d="M21 12a9 9 0 1 1-3-6.7L21 8M21 3v5h-5"/>') : ""}
                    ${queueGroup(t) < 2 || t.retry_at ? button("_sfCancelTask", "Stop download", "", '<rect x="6" y="6" width="12" height="12"/>') : ""}
                </div>
            </div>
        `;
    }

    // Change only what differs: a progress event must not take the focus, the scroll position or a click.
    function patchQueue(list, html) {
        if (!list.querySelector?.(".queue-item")) {
            list.innerHTML = html;
            return;
        }
        const held = document.activeElement;
        const heldId = list.contains(held) ? held.closest(".queue-item").dataset.id : null;
        const next = document.createElement("div");
        next.innerHTML = html;
        const old = new Map([...list.children].map((el) => [el.dataset.id, el]));
        [...next.children].forEach((fresh, i) => {
            const el = old.get(fresh.dataset.id) || fresh;
            old.delete(fresh.dataset.id);
            if (el !== fresh) {
                el.className = fresh.className;
                for (const part of [".queue-info", ".queue-buttons"]) {
                    const have = el.querySelector(part), want = fresh.querySelector(part);
                    if (have.innerHTML !== want.innerHTML) have.replaceWith(want);
                }
            }
            if (list.children[i] !== el) list.insertBefore(el, list.children[i] || null);
        });
        old.forEach((el) => el.remove());
        if (!heldId || document.activeElement === held) return;
        const row = [...list.children].find((el) => el.dataset.id === heldId);
        (held.isConnected ? held : row?.querySelector("button") || $("#btn-close-queue")).focus({ preventScroll: true });
    }

    function statusText(t) {
        switch (t.status) {
            case "queued": return "Waiting";
            case "resolving": return "Finding sources";
            case "downloading": return `Downloading ${Math.round(t.progress)}%`;
            case "converting": return "Converting";
            case "resampling": return "Converting to Hi-Res";
            case "embedding": return "Writing tags";
            case "completed": return t.error === IN_LIBRARY ? IN_LIBRARY : `Done${t.source ? ", from " + t.source : ""}`;
            case "failed": return "Failed"
                + (t.retry_at ? `, next try at ${new Date(t.retry_at * 1000).toLocaleTimeString()}` : "");
            case "cancelled": return "Stopped";
            default: return t.status;
        }
    }

    function updateQueueBadge() {
        fetch("/api/queue").then(r => r.json()).then(q => {
            const active = q.filter(t => !["completed", "failed", "cancelled"].includes(t.status)).length;
            queueBadge.textContent = active;
            queueBadge.classList.toggle("hidden", active === 0);
        }).catch(() => {});
    }

    // ── WebSocket Progress ──────────────────────────────────
    socket.on("download_progress", (data) => {
        const idx = queueData.findIndex((t) => t.id === data.id);
        if (idx >= 0) queueData[idx] = data;
        else queueData.push(data);
        if (!queueModal.classList.contains("hidden")) renderQueue();
        if (!queueModal.classList.contains("hidden")) refreshProviderHealth();
        updateQueueBadge();
        if (data.status === "completed") {
            if (data.error === IN_LIBRARY) toast(`"${data.title || data.url}" is already in your library`, "info");
            else toast(`"${data.title || data.url}" downloaded`, "success");
            // Refresh history if on history page
            if ($("#page-history").classList.contains("active")) loadHistory();
        }
        // The app tries again by itself, so only the last failure is worth a message.
        if (data.status === "failed" && !data.retry_at) toast(`"${data.title || data.url}" failed: ${data.error}`, "error");
        if (data.status === "cancelled") toast(`"${data.title || data.url}" stopped`, "info");
    });

    // ── Search Filters Modal ───────────────────────────────
    $("#btn-search-filters").addEventListener("click", () => {
        _syncSearchFilterModalFromState();
        openDialog(searchFilterModal);
    });
    $("#btn-close-search-filters").addEventListener("click", () => closeDialog(searchFilterModal));
    $("#btn-reset-search-filters").addEventListener("click", () => {
        _searchFilters = JSON.parse(JSON.stringify(_defaultSearchFilters));
        _syncSearchFilterModalFromState();
        _renderSearchFilterSummary();
    });
    $("#btn-apply-search-filters").addEventListener("click", () => {
        _applySearchFilterModalToState();
        closeDialog(searchFilterModal);
        if (_latestSearchPayload) _rerenderSearchFromState();
    });

    // ── Settings Modal ──────────────────────────────────────
    let _savedSettings = "";
    let _savedDir = "";
    const settingsValues = () => JSON.stringify([...$$("#settings-modal input, #settings-modal select")]
        .map((el) => el.type === "checkbox" ? el.checked : el.value));
    const updateSaveButton = () => $("#btn-save-settings").disabled = settingsValues() === _savedSettings;
    settingsModal.addEventListener("input", updateSaveButton);
    settingsModal.addEventListener("change", updateSaveButton);

    $("#btn-settings").addEventListener("click", async () => {
        try {
            const resp = await fetch("/api/settings");
            const s = await resp.json();
            $("#setting-dir").value = _savedDir = s.output_dir || "";
            $("#setting-source").value = s.preferred_source || "tidal";
            $("#setting-quality").value = s.quality || "LOSSLESS";
            $("#setting-lyrics").checked = s.embed_lyrics !== false;
            $("#setting-resample").checked = s.auto_resample !== false;
            showSourceListDate(s.source_list_updated_at);
        } catch (e) {
            toast("Could not load the settings", "error");
        }
        _savedSettings = settingsValues();
        updateSaveButton();
        $("#sources-result").textContent = "";
        $("#update-result").textContent = "";
        openDialog(settingsModal);
    });
    function showSourceListDate(seconds) {
        $("#sources-updated").textContent = seconds ? `Last update: ${fmtDate(seconds)}` : "";
    }
    $("#btn-close-settings").addEventListener("click", () => closeDialog(settingsModal));

    // ── Update Check ──────────────────────────────────────────
    $("#btn-check-update").addEventListener("click", checkForUpdates);

    async function checkForUpdates() {
        const result = $("#update-result");
        result.textContent = "Checking...";
        try {
            const resp = await fetch("/api/check-update");
            const data = await resp.json();
            const date = (data.published_at || "").slice(0, 10);
            result.textContent = data.error
                ? `Could not check for updates. ${data.error}`
                : data.update_available
                    ? `Version ${data.latest} (${date}) is available. You have ${data.current}. To update, run: docker compose pull && docker compose up -d`
                    : `You have the latest version (${data.current}).`;
        } catch (e) {
            result.textContent = `Could not check for updates. ${e.message}`;
        }
    }

    $("#btn-save-settings").addEventListener("click", async () => {
        const dir = $("#setting-dir").value;
        try {
            const resp = await fetch("/api/settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    output_dir: dir,
                    preferred_source: $("#setting-source").value,
                    quality: $("#setting-quality").value,
                    embed_lyrics: $("#setting-lyrics").checked,
                    auto_resample: $("#setting-resample").checked,
                }),
            });
            if (!resp.ok) throw new Error("Could not save the settings");
            // Pages that showed the old download folder follow the new one.
            Object.values(folders).forEach(({ input }) => {
                if (dir.trim() && $(input).value === _savedDir) $(input).value = dir.trim();
            });
            toast("Settings saved", "success");
            closeDialog(settingsModal);
        } catch (e) {
            toast(e.message, "error");
        }
    });

    $("#btn-sync-proxies").addEventListener("click", async () => {
        const btn = $("#btn-sync-proxies");
        const result = $("#sources-result");
        btn.disabled = true;
        result.textContent = "Refreshing...";
        try {
            const resp = await fetch("/api/proxies/refresh", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
            });
            const data = await resp.json();
            if (!resp.ok || data.error) throw new Error(data.error || "Could not refresh the source list");
            result.textContent = `Source list updated from ${data.registry_repo}.`;
            showSourceListDate(data.updated_at);
        } catch (e) {
            result.textContent = e.message || "Could not refresh the source list";
        } finally {
            btn.disabled = false;
        }
    });

    // ── Auto-fill download directory in tabs ─────────────────
    async function fillDownloadDir() {
        try {
            const resp = await fetch("/api/settings");
            const s = await resp.json();
            const dir = s.output_dir || "";
            if (dir) {
                if ($("#files-path") && !$("#files-path").value) $("#files-path").value = dir;
                if ($("#analysis-path") && !$("#analysis-path").value) $("#analysis-path").value = dir;
                if ($("#resample-dir") && !$("#resample-dir").value) $("#resample-dir").value = dir;
            }
        } catch (e) { /* ignore */ }
    }
    fillDownloadDir();
    refreshResampleSchedules();

    // Refresh schedules when returning to the app while the Resample page is open.
    window.addEventListener("focus", () => {
        if ($("#page-resample").classList.contains("active")) refreshResampleSchedules();
    });

    // ── Helpers ──────────────────────────────────────────────
    function showLoading(text) {
        hideAll();
        $("#loading-text").textContent = text;
        loading.classList.remove("hidden");
    }

    // The reason stays in the page until the next search or link.
    function showFailure(title, reason) {
        hideAll();
        const card = $("#resolve-results");
        card.classList.remove("hidden");
        card.innerHTML = `<div class="empty-state" role="alert"><p class="empty-title">${esc(title)}</p><p class="hint">${esc(reason)}</p></div>`;
    }
    function hideAll() {
        $("#search-results").classList.add("hidden");
        $("#resolve-results").classList.add("hidden");
        loading.classList.add("hidden");
        empty.classList.add("hidden");
    }

    function fmtDate(seconds) {
        return new Date(seconds * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    }

    function fmtDuration(ms) {
        if (!ms) return "";
        const s = Math.round(ms / 1000);
        const m = Math.floor(s / 60);
        return `${m}:${String(s % 60).padStart(2, "0")}`;
    }

    function fmtSize(bytes) {
        if (!bytes) return "0 B";
        const units = ["B", "KB", "MB", "GB"];
        let i = 0;
        let size = bytes;
        while (size >= 1024 && i < units.length - 1) { size /= 1024; i++; }
        return `${size.toFixed(i ? 1 : 0)} ${units[i]}`;
    }

    function esc(str) {
        if (!str) return "";
        const div = document.createElement("div");
        div.textContent = str;
        return div.innerHTML.replace(/'/g, "&#39;").replace(/"/g, "&quot;");
    }

    function escJs(value) {
        // For a single-quoted JS string inside a double-quoted HTML attribute: JS escapes first, then HTML.
        return esc(String(value ?? "")
            .replace(/[\\']/g, "\\$&")
            .replace(/\n/g, "\\n")
            .replace(/\r/g, "\\r")
            .replace(/\u2028/g, "\\u2028")
            .replace(/\u2029/g, "\\u2029"));
    }

    function jsNum(value) {
        const n = Number(value);
        return Number.isFinite(n) ? n : 0;
    }

    function serviceBadge(name) {
        if (!name) return "";
        return `<span class="service-badge">${esc(name)}</span>`;
    }

    function toast(msg, type = "") {
        const el = document.createElement("div");
        el.className = `toast ${type}`;
        const kind = document.createElement("strong");
        kind.className = "toast-kind";
        kind.textContent = { success: "Done", error: "Error" }[type] || "Info";
        el.append(kind, msg);
        const box = $("#toast-container");
        box.appendChild(el);
        while (box.children.length > 3) box.firstElementChild.remove();
        setTimeout(() => el.remove(), 5000);
    }

    // ── Music Player ────────────────────────────────────────
    const PLAY_PATH = '<polygon points="6 3 20 12 6 21 6 3"/>';
    const PAUSE_PATH = '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>';
    const MUSIC_TYPES = { flac: "audio/flac", mp3: "audio/mpeg", m4a: "audio/mp4", opus: 'audio/ogg; codecs="opus"' };
    const music = $("#music-player");
    let _playlist = [], _track = -1;
    let _loads = 0;        // a later load makes an older error check void
    let _heard = false;    // a track of this list has played
    let _seeking = false;  // the user moves the time bar
    let _recent = [];   // the albums of the start page

    function playBtn(title, call) {
        return `<button type="button" class="btn-preview btn-play" title="Play" aria-label="Play ${esc(title)}" onclick="${call}"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">${PLAY_PATH}</svg></button>`;
    }

    const fileUrl = (kind, path) => `/api/files/${kind}?path=${encodeURIComponent(path)}`;

    function toTrack(path, { title, artist, album } = {}, cover = "") {
        return { path, title: title || path.split("/").pop(), artist: artist || "", album: album || "", cover: cover || fileUrl("cover", path) };
    }

    // The tracks of one album: each file one time, in the order of the numbers in the names.
    function albumTracks(items) {
        const byPath = new Map(items.filter((i) => i.path).map((i) => [i.path, i]));
        const fileName = (path) => path.split("/").pop();
        return [...byPath.keys()]
            .sort((a, b) => fileName(a).localeCompare(fileName(b), undefined, { numeric: true }))
            .map((path) => toTrack(path, byPath.get(path), byPath.get(path).cover_url));
    }

    function playList(tracks, start = 0) {
        if (!tracks[start]) return;
        _playlist = tracks;
        _heard = false;
        _loadTrack(start);
    }

    window.sfPlayFile = function (path) {
        const files = fileState.files.files;
        playList(files.map((f) => toTrack(f.path, f.metadata || { title: f.name })), files.findIndex((f) => f.path === path));
    };
    window.sfPlayTask = function (id) {
        const task = queueData.find((t) => String(t.id) === id);
        if (task?.output_path) playList([toTrack(task.output_path, task, task.cover_url)]);
    };
    // No request before play(): an iPhone allows sound only directly after the tap.
    window.sfPlayRecent = function (index) {
        playList(albumTracks(_recent[index]?.items || []));
    };

    // Runs without a wait, so that play() still belongs to the tap.
    function _loadTrack(index) {
        _track = index;
        _loads++;
        _seeking = false;
        const track = _playlist[index];
        _stopPreview();
        $("#player").classList.remove("hidden");
        document.documentElement.classList.add("has-player");
        $("#player-title").textContent = track.title;
        $("#player-title").title = track.title;
        $("#player-artist").textContent = track.artist;
        $("#player-cover").src = track.cover;
        _showMetadata(track);
        const ext = track.path.split(".").pop().toLowerCase();
        if (MUSIC_TYPES[ext] && !music.canPlayType(MUSIC_TYPES[ext])) {
            _unload();
            _showTime();
            _skip(`This browser cannot play ${fileFormat(track.path)} files.`);
            return;
        }
        music.src = fileUrl("stream", track.path);
        _showTime();
        _playMusic();
    }

    function _unload() {
        _loads++;
        music.pause();
        music.removeAttribute("src");
        music.load();
    }

    function _playMusic() {
        _stopPreview();
        // A file that cannot play also sends "error". A blocked start stays paused.
        music.play()?.catch(() => {});
    }

    // Only forward, and it stops at the last track, so bad files cannot make a loop.
    function _skip(reason) {
        toast(reason, "error");
        if (_track < _playlist.length - 1) _loadTrack(_track + 1);
    }

    async function _musicFailed() {
        const track = _playlist[_track];
        const src = music.getAttribute("src");
        const code = music.error?.code;
        const load = _loads;
        if (!track || !src || code === 1) return;
        _showState();
        let status = 0;
        try { status = (await fetch(src, { method: "HEAD" })).status; } catch (e) { /* no connection */ }
        if (load !== _loads) return;
        const missing = "The file was not found in the download folder.";
        // Nothing played yet: probably the whole folder is outside the download folder.
        if (status === 404) (_heard ? _skip : (reason) => toast(reason, "error"))(missing);
        // Without the server the next track fails too.
        else if (!status || status >= 500 || code === 2) toast("The connection to the server was lost.", "error");
        else if (code === 3) _skip("This file is damaged, or this browser cannot decode it.");
        else _skip(`This browser cannot play ${fileFormat(track.path)} files.`);
    }

    function togglePlay() {
        if (!_playlist[_track]) return;
        if (music.error || !music.getAttribute("src")) _loadTrack(_track);
        else if (music.paused) _playMusic();
        else music.pause();
    }

    function nextTrack() {
        if (_track < _playlist.length - 1) _loadTrack(_track + 1);
    }

    function previousTrack() {
        if (music.currentTime > 3) music.currentTime = 0;
        else if (_track > 0) _loadTrack(_track - 1);
    }

    function closePlayer() {
        _playlist = [];
        _track = -1;
        _unload();
        $("#player").classList.add("hidden");
        document.documentElement.classList.remove("has-player");
        _showMetadata(null);
        $(".nav-tab.active").focus({ preventScroll: true });
    }

    function _showState() {
        const playing = !music.paused;
        $("#player-play").setAttribute("aria-label", playing ? "Pause" : "Play");
        $("#player-play").title = playing ? "Pause" : "Play";
        $("#player-play-icon").innerHTML = playing ? PAUSE_PATH : PLAY_PATH;
        $("#player").classList.toggle("playing-now", playing);
        if (navigator.mediaSession) navigator.mediaSession.playbackState = !_playlist.length ? "none" : playing ? "playing" : "paused";
    }

    function _showTime() {
        const length = Number.isFinite(music.duration) ? music.duration : 0;
        const now = Math.min(music.currentTime || 0, length);
        const seek = $("#player-seek");
        seek.max = Math.floor(length);
        if (!_seeking) seek.value = Math.floor(now);
        seek.disabled = !length;
        if (!_seeking) _showPosition(now, length);
        $("#player-length").textContent = _timeText(length);
        for (const [button, off] of [[$("#player-previous"), _track <= 0 && now <= 3], [$("#player-next"), _track >= _playlist.length - 1]]) {
            // A disabled button loses the focus.
            if (off && document.activeElement === button) $("#player-play").focus();
            button.disabled = off;
        }
        if (length) navigator.mediaSession?.setPositionState?.({ duration: length, position: now, playbackRate: music.playbackRate || 1 });
    }

    const _timeText = (seconds) => fmtDuration(seconds * 1000) || "0:00";

    function _showPosition(now, length) {
        $("#player-seek").setAttribute("aria-valuetext", `${_timeText(now)} of ${_timeText(length)}`);
        $("#player-time").textContent = _timeText(now);
        $("#player-seek").style.setProperty("--pos", `${length ? (100 * now) / length : 0}%`);
    }

    // The lock screen of a phone.
    function _showMetadata(track) {
        if (!navigator.mediaSession || !window.MediaMetadata) return;
        try {
            navigator.mediaSession.metadata = track && new window.MediaMetadata({
                title: track.title, artist: track.artist, album: track.album, artwork: [{ src: track.cover }],
            });
        } catch (e) { /* a cover address that is not valid must not stop the music */ }
    }

    if (navigator.mediaSession) {
        const actions = {
            play: () => { if (music.paused) togglePlay(); },
            pause: () => music.pause(),
            previoustrack: previousTrack,
            nexttrack: nextTrack,
            seekto: (e) => { music.currentTime = e.seekTime; },
        };
        for (const [name, run] of Object.entries(actions)) {
            try { navigator.mediaSession.setActionHandler(name, run); } catch (e) { /* not supported */ }
        }
    }

    music.addEventListener("play", () => { _stopPreview(); _showState(); });
    music.addEventListener("pause", _showState);
    music.addEventListener("ended", () => { _showState(); nextTrack(); });
    music.addEventListener("error", _musicFailed);
    for (const type of ["timeupdate", "durationchange", "emptied"]) music.addEventListener(type, _showTime);
    // Not at "play": the music goes on when no preview is found.
    $("#preview-player").addEventListener("playing", () => music.pause());
    $("#player-play").addEventListener("click", togglePlay);
    $("#player-previous").addEventListener("click", previousTrack);
    $("#player-next").addEventListener("click", nextTrack);
    $("#player-close").addEventListener("click", closePlayer);
    music.addEventListener("playing", () => { _heard = true; });
    // The position is set on release, so that a move does not start many range requests.
    $("#player-seek").addEventListener("input", () => {
        _seeking = true;
        _showPosition(Number($("#player-seek").value), Number($("#player-seek").max));
    });
    $("#player-seek").addEventListener("change", () => {
        _seeking = false;
        music.currentTime = Number($("#player-seek").value);
    });
    // A move that ends where it started sends no "change".
    for (const type of ["pointerup", "pointercancel", "blur"]) {
        $("#player-seek").addEventListener(type, () => setTimeout(() => { _seeking = false; }));
    }

    // ── Logo ────────────────────────────────────────────────
    // To the start page without a load, which would stop the music.
    $(".logo a").addEventListener("click", (e) => {
        if (e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
        _searchSeq++;
        _searching = false;
        _latestSearchPayload = null;
        _resetResultRows();
        for (const input of [searchInput, searchTrackInput, searchArtistInput, searchAlbumInput]) input.value = "";
        _syncSearchButton();
        hideAll();
        empty.classList.remove("hidden");
        $('.nav-tab[data-page="search"]').click();  // loads "Recent downloads" again
        window.scrollTo(0, 0);
    });

    // ── Preview Player ────────────────────────────────────────
    const PREVIEW_PLAY_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
    const PREVIEW_PAUSE_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>';
    const PREVIEW_SPINNER_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="20" stroke-dashoffset="10"><animateTransform attributeName="transform" type="rotate" from="0 12 12" to="360 12 12" dur="1s" repeatCount="indefinite"/></circle></svg>';

    let _preview = null;
    const _noPreview = new Set();  // addresses that answered 404

    // Not `disabled`: the button keeps the focus.
    function _greyPreview(btn) {
        const name = (btn.getAttribute("aria-label") || "").replace(/^Preview/, "No preview for");
        btn.setAttribute("aria-label", name);
        btn.setAttribute("title", name);
        btn.setAttribute("aria-disabled", "true");
    }

    function _endPreview() {
        const { btn } = _preview;
        _preview = null;
        btn.classList.remove("playing", "loading");
        btn.innerHTML = PREVIEW_PLAY_SVG;
    }

    function _stopPreview() {
        if (!_preview) return;
        _endPreview();
        document.getElementById("preview-player").pause();
    }

    window.sfTogglePreview = function (url, btn) {
        const player = document.getElementById("preview-player");
        if (!url || !player) return;
        if (_noPreview.has(url)) return _greyPreview(btn);

        const previous = _preview?.btn;
        _stopPreview();
        if (previous === btn) return;

        // Late events of a replaced preview must not touch the new one.
        const preview = _preview = { btn };
        const end = () => {
            if (_preview !== preview) return false;
            _endPreview();
            return true;
        };
        const fail = () => {
            if (end()) _previewFailed(url, btn);
        };

        btn.classList.add("loading");
        btn.innerHTML = PREVIEW_SPINNER_SVG;
        player.src = url;
        player.onerror = fail;
        player.onended = end;

        // play() must run inside the click: with preload="none" nothing loads before it.
        player.play().then(() => {
            if (_preview !== preview) return;
            btn.classList.remove("loading");
            btn.classList.add("playing");
            btn.innerHTML = PREVIEW_PAUSE_SVG;
        }).catch((err) => (err.name === "AbortError" ? end() : fail()));
    };

    // The audio element gives no status, so our own route is asked again.
    async function _previewFailed(url, btn) {
        let status;
        if (url.startsWith("/api/song-preview?")) {
            try { status = (await fetch(url, { redirect: "manual" })).status; } catch (e) { /* offline */ }
        }
        // 400: a title or name is too long to search.
        const none = status === 404 || status === 400;
        if (none) {
            _noPreview.add(url);
            _greyPreview(btn);
        }
        if (none) toast("No preview found for this song.", "info");
        else toast("Preview is not available now. Try again later.", "error");
    }

    // The row's own preview, else our route, which finds the same recording.
    function _previewUrl(t) {
        if (t.preview_url) return t.preview_url;
        const duration = jsNum(t.duration_ms);
        const spotify = /^https:\/\/open\.spotify\.com\/(intl-[\w-]+\/)?track\//.test(t.url || "") ? t.url : "";
        // Without a length no search can match. A Spotify track needs no search.
        if (!spotify && !(t.title && t.artist && duration > 0)) return "";
        const fields = { title: t.title, artist: t.artist, album: t.album, duration_ms: duration || "", isrc: t.isrc, url: spotify };
        return `/api/song-preview?${new URLSearchParams(Object.entries(fields).filter(([, value]) => value))}`;
    }

    // `play` stays in the click: an iPhone blocks sound after a request.
    function previewBtn(t) {
        const url = _previewUrl(t);
        const none = !url || _noPreview.has(url);
        const name = `${none ? "No preview for" : "Preview"}${t.title ? ` ${esc(t.title)}` : ""}`;
        const state = none ? ' aria-disabled="true"' : ` onclick="window.sfTogglePreview('${escJs(url)}', this)"`;
        return `<button type="button" class="btn-preview"${state} title="${none ? name : "Preview"}" aria-label="${name}"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>`;
    }

    function _watchSentinel(sentinelId, callback) {
        const old = _sectionObservers.get(sentinelId);
        if (old) { old.disconnect(); _sectionObservers.delete(sentinelId); }
        const el = $(`#${sentinelId}`);
        if (!el) return;
        const obs = new IntersectionObserver((entries) => {
            if (entries[0].isIntersecting) callback();
        }, { rootMargin: '300px 0px' });
        obs.observe(el);
        _sectionObservers.set(sentinelId, obs);
    }

    function _unwatchSentinel(sentinelId) {
        const old = _sectionObservers.get(sentinelId);
        if (old) { old.disconnect(); _sectionObservers.delete(sentinelId); }
    }

    // Init
    _renderSearchFilterSummary();
    updateQueueBadge();
    loadRecent();
    // Load history on init if history page is active
    if ($("#page-history").classList.contains("active")) loadHistory();
})();
