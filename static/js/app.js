/* SongsFetch - Frontend Application */

(function () {
    "use strict";

    // ── State ───────────────────────────────────────────────
    let queueData = [];
    let loadedAudioFiles = [];
    let resampleFiles = [];
    let scheduledResampleJobs = [];
    const socket = io();

    // ── Pagination / lazy-load state ────────────────────────
    let searchPagination = { q: '', offset: 0, loading: false, hasMore: false };
    let filesState = { path: '', offset: 0, loading: false, hasMore: false };
    let analysisState = { path: '', offset: 0, loading: false, hasMore: false };
    let resampleState = { path: '', offset: 0, loading: false, hasMore: false };
    const _sectionObservers = new Map();

    // ── DOM refs ────────────────────────────────────────────
    const $ = (s) => document.querySelector(s);
    const $$ = (s) => document.querySelectorAll(s);

    const searchInput = $("#search-input");
    const searchFilters = $("#search-filters");
    const urlInput = $("#url-input");
    const loading = $("#loading");
    const empty = $("#empty");
    const queueModal = $("#queue-modal");
    const settingsModal = $("#settings-modal");
    const searchFilterModal = $("#search-filter-modal");
    const queueBadge = $("#queue-badge");

    // ── Page Navigation ─────────────────────────────────────
    $$(".nav-tab").forEach((tab) => {
        tab.addEventListener("click", () => {
            $$(".nav-tab").forEach((t) => t.classList.remove("active"));
            $$(".page").forEach((p) => p.classList.remove("active"));
            tab.classList.add("active");
            $(`#page-${tab.dataset.page}`).classList.add("active");
            if (tab.dataset.page === "history") loadHistory();
            if (tab.dataset.page === "resample") refreshResampleSchedules();
        });
    });

    // ── Observe page visibility for history ──────────────────
    const historyPage = $("#page-history");
    const historyObserver = new MutationObserver(() => {
        if (historyPage.classList.contains("active")) loadHistory();
    });
    historyObserver.observe(historyPage, { attributes: true, attributeFilter: ["class"] });

    // ── Search Sub-tabs ─────────────────────────────────────
    $$("#page-search .tab").forEach((tab) => {
        tab.addEventListener("click", () => {
            $$("#page-search .tab").forEach((t) => t.classList.remove("active"));
            $$("#page-search .tab-content").forEach((c) => c.classList.remove("active"));
            tab.classList.add("active");
            $(`#tab-${tab.dataset.tab}`).classList.add("active");
        });
    });

    // ── Qobuz Search ────────────────────────────────────────
    $("#btn-search").addEventListener("click", doSearch);
    searchInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") doSearch();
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
                if (mainVal && !searchTrackInput.value && !searchArtistInput.value && !searchAlbumInput.value) {
                    searchTrackInput.value = mainVal;
                }
                searchTrackInput.focus();
            } else {
                // Collapse: compose main input from advanced fields if they have values
                const combined = _buildAdvancedQuery();
                if (combined) searchInput.value = combined;
                searchInput.focus();
            }
        });

        // Enter key in any advanced field triggers search
        [searchTrackInput, searchArtistInput, searchAlbumInput].forEach((inp) => {
            if (inp) inp.addEventListener("keydown", (e) => {
                if (e.key === "Enter") doSearch();
            });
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
        if (_advancedMode) {
            return _buildAdvancedQuery();
        }
        return searchInput.value.trim();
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

    // ── Search state for incremental rendering ──────────────────────────
    let _searchState = null;   // { q, doneSections, rendered }
    let _latestSearchPayload = null;

    // ── Section modal state ──────────────────────────────────────────────
    const SECTION_PAGE_SIZE = 50;
    let _sectionModalKey = null;    // currently open section key
    let _sectionModalRendered = 0;  // items rendered so far in modal
    let _sectionModalObserver = null;

    function _openSectionModal(sectionKey) {
        const d = _latestSearchPayload || {};
        const searchSource = d.source || "qobuz";
        let allItems, label, rowRenderer;
        if (sectionKey === "tracks") {
            allItems = _isSectionEnabled("tracks") ? _applyServiceFiltersToTracks(d.tracks || []) : [];
            label = "Tracks"; rowRenderer = _renderTrackRow;
        } else if (sectionKey === "artists") {
            allItems = _isSectionEnabled("artists") ? _applyServiceFiltersToItems(d.artists || []) : [];
            label = "Artists"; rowRenderer = _renderArtistRow;
        } else if (sectionKey === "albums") {
            allItems = _isSectionEnabled("albums") ? _applyServiceFiltersToItems(d.albums || []) : [];
            label = "Albums"; rowRenderer = _renderAlbumRow;
        } else return;

        if (!allItems.length) return;

        _sectionModalKey = sectionKey;
        _sectionModalRendered = 0;

        const modal = $("#section-modal");
        const titleEl = $("#section-modal-title");
        const countEl = $("#section-modal-count");
        const bodyEl = $("#section-modal-body");

        titleEl.textContent = label;
        countEl.textContent = allItems.length;

        // Build initial batch
        const initialSlice = allItems.slice(0, SECTION_PAGE_SIZE);
        const html = initialSlice.map((item) => rowRenderer(item, searchSource)).join("");
        bodyEl.innerHTML = `<div class="section-modal-scroll" id="section-modal-scroll">${html}</div>`;
        _sectionModalRendered = initialSlice.length;
        countEl.textContent = `${_sectionModalRendered} / ${allItems.length}`;

        modal.classList.remove("hidden");
        document.body.style.overflow = "hidden";

        // Set up infinite scroll inside modal
        _setupSectionModalScroll(sectionKey, allItems, rowRenderer, searchSource);
    }
    window.sfOpenSectionModal = _openSectionModal;

    function _setupSectionModalScroll(sectionKey, allItems, rowRenderer, searchSource) {
        if (_sectionModalObserver) { _sectionModalObserver.disconnect(); _sectionModalObserver = null; }
        if (_sectionModalRendered >= allItems.length) return;

        const scrollContainer = document.getElementById("section-modal-scroll");
        if (!scrollContainer) return;

        // Add sentinel
        let sentinel = document.getElementById("section-modal-sentinel");
        if (!sentinel) {
            sentinel = document.createElement("div");
            sentinel.id = "section-modal-sentinel";
            sentinel.className = "section-sentinel";
            sentinel.textContent = "Loading more...";
            scrollContainer.appendChild(sentinel);
        }

        _sectionModalObserver = new IntersectionObserver((entries) => {
            if (!entries[0].isIntersecting) return;
            const currentCount = _sectionModalRendered;
            if (currentCount >= allItems.length) {
                _sectionModalObserver.disconnect();
                _sectionModalObserver = null;
                const s = document.getElementById("section-modal-sentinel");
                if (s) s.remove();
                return;
            }
            const nextBatch = allItems.slice(currentCount, currentCount + SECTION_PAGE_SIZE);
            if (!nextBatch.length) return;
            const batchHtml = nextBatch.map((item) => rowRenderer(item, searchSource)).join("");
            // Insert before sentinel
            sentinel.insertAdjacentHTML("beforebegin", batchHtml);
            _sectionModalRendered = currentCount + nextBatch.length;
            // Update count
            const countEl = document.getElementById("section-modal-count");
            if (countEl) countEl.textContent = `${_sectionModalRendered} / ${allItems.length}`;
            // If all loaded, remove sentinel
            if (_sectionModalRendered >= allItems.length) {
                _sectionModalObserver.disconnect();
                _sectionModalObserver = null;
                sentinel.remove();
            }
        }, { root: scrollContainer, rootMargin: "300px 0px" });
        _sectionModalObserver.observe(sentinel);
    }

    window.sfCloseSectionModal = function () {
        _stopPreview();
        $("#section-modal").classList.add("hidden");
        document.body.style.overflow = "";
        _sectionModalKey = null;
        _sectionModalRendered = 0;
        if (_sectionModalObserver) { _sectionModalObserver.disconnect(); _sectionModalObserver = null; }
    };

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

    function _applyServiceFiltersToTracks(tracks) {
        return (tracks || []).filter((t) => _isServiceEnabled(t));
    }

    function _applyServiceFiltersToItems(items) {
        // Generic filter for albums, artists, etc.
        return (items || []).filter((item) => _isServiceEnabled(item));
    }

    function _renderSearchFilterSummary() {
        const summaryEl = $("#search-filter-summary");
        if (!summaryEl) return;
        const sectionKeys = Object.keys(_searchFilters.sections).filter((k) => _searchFilters.sections[k]);
        const serviceKeys = Object.keys(_searchFilters.services).filter((k) => _searchFilters.services[k]);
        summaryEl.textContent = `${sectionKeys.length} sections · ${serviceKeys.length} services enabled`;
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
        return _applyServiceFiltersToTracks(merged);
    }

    function _rerenderSearchFromState() {
        const d = _latestSearchPayload || {};
        const mergedTracks = _composeMergedTracks(
            d.tracks || [],
            d.youtube_tracks || [],
            d.deezer_tracks || [],
            d.soundcloud_tracks || []
        );
        renderSearchResults(
            mergedTracks,
            d.artists || [],
            d.albums || [],
            d.youtube_tracks || [],
            d.deezer_tracks || [],
            d.soundcloud_tracks || [],
            d.source || ""
        );
    }

    async function doSearch() {
        const q = _getSearchQuery();
        if (!q) return;
        _unwatchSentinel('search-tracks-sentinel');

        // Close any open section modal
        window.sfCloseSectionModal();

        // Reset incremental state
        searchPagination = { q, offset: 0, loading: false, hasMore: false };
        _searchState = { q, doneSections: new Set(), rendered: false };

        // Show loading skeleton
        _latestSearchPayload = null;
        showLoading();
        if (searchFilters) searchFilters.classList.remove("hidden");

        // Set up SocketIO listeners for incremental results
        const onPartial = (payload) => {
            if (!_searchState) return;
            if (payload && payload.q && payload.q !== _searchState.q) return;
            _searchState.doneSections.add(payload.section);
            // If HTTP response hasn't rendered yet, update incrementally
            if (!_searchState.rendered) {
                _applyPartialResults(payload);
            }
        };
        const onDone = (payload) => {
            if (!_searchState) return;
            if (payload && payload.q && payload.q !== _searchState.q) return;
            _searchState.rendered = true;
            _searchState = null;
            socket.off("search_partial", onPartial);
            socket.off("search_done", onDone);
        };
        socket.on("search_partial", onPartial);
        socket.on("search_done", onDone);

        try {
            const sid = socket.id || "";
            const advParams = _getAdvancedParams();
            let url = `/api/search?q=${encodeURIComponent(q)}&sid=${encodeURIComponent(sid)}`;
            if (advParams) url += `&${advParams}`;
            const resp = await fetch(url);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const mergedTracks = _composeMergedTracks(
                data.tracks || [],
                data.youtube_tracks || [],
                data.deezer_tracks || [],
                data.soundcloud_tracks || []
            );
            _latestSearchPayload = {
                ...data,
                tracks: mergedTracks,
            };

            // Mark all sections as done so socket events are ignored.
            // Guard against race: search_done can null out _searchState before fetch resolves.
            if (_searchState && _searchState.q === q) {
                _searchState.rendered = true;
                _searchState = null;
            }
            socket.off("search_partial", onPartial);
            socket.off("search_done", onDone);

            searchPagination.hasMore = !!data.has_more;
            searchPagination.offset = (data.tracks || []).length;
            renderSearchResults(
                mergedTracks,
                data.artists || [],
                data.albums || [],
                data.youtube_tracks || [],
                data.deezer_tracks || [],
                data.soundcloud_tracks || [],
                data.source || ""
            );
        } catch (e) {
            _searchState = null;
            socket.off("search_partial", onPartial);
            socket.off("search_done", onDone);
            toast(e.message, "error");
            showEmpty();
        }
    }

    /** Apply incremental partial results from a SocketIO search_partial event. */
    function _applyPartialResults(payload) {
        const { section, data, source, has_more, append } = payload;
        const shouldAppend = !!append;

        if (section === "tracks") {
            _searchState._tracks = shouldAppend
                ? _mergeUnique(_searchState._tracks || [], data || [], "tracks")
                : (data || []);
        }
        if (section === "artists") {
            _searchState._artists = shouldAppend
                ? _mergeUnique(_searchState._artists || [], data || [], "artists")
                : (data || []);
        }
        if (section === "albums") {
            _searchState._albums = shouldAppend
                ? _mergeUnique(_searchState._albums || [], data || [], "albums")
                : (data || []);
        }
        if (section === "youtube_tracks") {
            _searchState._ytTracks = shouldAppend
                ? _mergeUnique(_searchState._ytTracks || [], data || [], "tracks")
                : (data || []);
            _searchState._tracks = _mergeUnique(_searchState._tracks || [], data || [], "tracks");
        }
        if (section === "deezer_tracks") {
            _searchState._dzTracks = shouldAppend
                ? _mergeUnique(_searchState._dzTracks || [], data || [], "tracks")
                : (data || []);
            _searchState._tracks = _mergeUnique(_searchState._tracks || [], data || [], "tracks");
        }
        if (section === "soundcloud_tracks") {
            _searchState._scTracks = shouldAppend
                ? _mergeUnique(_searchState._scTracks || [], data || [], "tracks")
                : (data || []);
            _searchState._tracks = _mergeUnique(_searchState._tracks || [], data || [], "tracks");
        }

        const tracks = _searchState._tracks || [];
        const artists = _searchState._artists || [];
        const albums = _searchState._albums || [];
        const ytTracks = _searchState._ytTracks || [];
        const dzTracks = _searchState._dzTracks || [];
        const scTracks = _searchState._scTracks || [];

        // Update pagination state if tracks section arrived
        if (section === "tracks") {
            searchPagination.hasMore = !!has_more;
            searchPagination.offset = tracks.length;
        }

        // For partial: only render sections that have arrived so far
        const partialSource = source || "qobuz";
        _latestSearchPayload = {
            tracks: _searchState._tracks || [],
            artists: _searchState._artists || [],
            albums: _searchState._albums || [],
            youtube_tracks: _searchState._ytTracks || [],
            deezer_tracks: _searchState._dzTracks || [],
            soundcloud_tracks: _searchState._scTracks || [],
            source: partialSource,
        };
        _renderIncrementalSearchResults(tracks, artists, albums, ytTracks, dzTracks, scTracks, partialSource);
    }

    // ── Individual row renderers ────────────────────────────────────────

    function _renderTrackRow(t, searchSource) {
        return `<div class="track-row">
            <img class="track-cover" src="${esc(t.cover_url || '')}" alt="" loading="lazy"
                 onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect fill=%22%23262626%22 width=%2248%22 height=%2248%22/></svg>'">
            <div class="track-info">
                <div class="track-title">${esc(t.title)}</div>
                <div class="track-artist">${esc(t.artist)}${t.album ? ' · ' + esc(t.album) : ''}</div>
                <div class="track-meta">${serviceBadge(t.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}${t.isrc ? ' <span>ISRC: ' + esc(t.isrc) + '</span>' : ''}${t.hires ? ' <span>Hi-Res</span>' : ''}${t.sample_rate ? ' <span>' + esc(t.sample_rate) + 'kHz/' + esc(t.bit_depth) + 'bit</span>' : ''}</div>
            </div>
            <span class="track-duration">${fmtDuration(t.duration_ms)}</span>
            <div class="track-actions">
                ${previewBtn(t.preview_url)}
                <button class="btn-dl" onclick="window.sfDownload('${escJs(t.url || '')}','${escJs(t.isrc || '')}','${escJs(t.title)}','${escJs(t.artist)}','${escJs(t.album || '')}','${escJs(t.cover_url || '')}',${jsNum(t.duration_ms)},${jsNum(t.track_number)},${jsNum(t.total_tracks)},${jsNum(t.disc_number)},'${escJs(t.year || '')}')">Download</button>
            </div>
        </div>`;
    }

    function _renderArtistRow(a, searchSource) {
        const src = escJs(a.source || searchSource || 'qobuz');
        return `<div class="track-row artist-row">
                <img class="track-cover" src="${esc(a.image_url || '')}" alt="" loading="lazy" style="border-radius:50%"
                     onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect fill=%22%23262626%22 width=%2248%22 height=%2248%22 rx=%2224%22/></svg>'">
                <div class="track-info">
                    <div class="track-title">${esc(a.name)}</div>
                    <div class="track-artist">${a.albums_count ? esc(a.albums_count) + ' albums' : 'Artist'}</div>
                    <div class="track-meta">${serviceBadge(a.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}</div>
                </div>
                <div class="track-actions album-actions">
                    <button class="btn-ghost" onclick="window.sfOpenDetailModal('artist','${escJs(a.id || '')}','${src}','${escJs(a.name || '')}','','${escJs(a.image_url || '')}')">View</button>
                </div>
            </div>`;
    }

    function _renderAlbumRow(al, searchSource) {
        const src = escJs(al.source || searchSource || 'qobuz');
        return `<div class="track-row album-row">
                <img class="track-cover" src="${esc(al.cover_url || '')}" alt="" loading="lazy"
                     onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect fill=%22%23262626%22 width=%2248%22 height=%2248%22/></svg>'">
                <div class="track-info">
                    <div class="track-title">${esc(al.title)}</div>
                    <div class="track-artist">${esc(al.artist)}${al.tracks_count ? ' · ' + esc(al.tracks_count) + ' tracks' : ''}${al.release_date ? ' · ' + esc(al.release_date.substring(0, 4)) : ''}</div>
                    <div class="track-meta">${serviceBadge(al.service || (searchSource === "itunes" ? "Apple Music" : "Qobuz"))}${al.hires ? ' <span>Hi-Res</span>' : ''}</div>
                </div>
                <div class="track-actions album-actions">
                    <button class="btn-ghost" onclick="window.sfOpenDetailModal('album','${escJs(al.id || '')}','${src}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">View</button>
                    <button class="btn-dl" onclick="window.sfDownloadAlbum('${escJs(al.id || '')}','${src}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">Download Album</button>
                </div>
            </div>`;
    }

    // ── Section heading builder (click opens modal) ───────────────────

    const _chevronSvg = '<svg class="section-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';

    function _buildSectionHeading(sectionKey, label, totalCount) {
        return `<div class="results-section" id="${sectionKey}-results-section">
            <h3 class="results-heading" data-section-heading="${sectionKey}" onclick="window.sfOpenSectionModal('${escJs(sectionKey)}')">
                ${_chevronSvg}${esc(label)}<span class="section-count">${totalCount}</span>
            </h3>
        </div>`;
    }

    function _renderSectionWithPaging(sectionKey, label, allItems, rowRenderer, searchSource) {
        if (!allItems.length) return '';
        return _buildSectionHeading(sectionKey, label, allItems.length);
    }

    // ── Section renderers (used by incremental + final) ─────────────────

    function _renderArtistsSection(artists, searchSource) {
        return _renderSectionWithPaging("artists", "Artists", artists, _renderArtistRow, searchSource);
    }

    function _renderAlbumsSection(albums, searchSource) {
        return _renderSectionWithPaging("albums", "Albums", albums, _renderAlbumRow, searchSource);
    }

    function _renderTracksSection(tracks, searchSource) {
        return _renderSectionWithPaging("tracks", "Tracks", tracks, _renderTrackRow, searchSource);
    }

    /** Render only the sections that have data so far, with loading indicators for pending sections. */
    function _renderIncrementalSearchResults(tracks, artists, albums, youtubeTracks, deezerTracks, soundcloudTracks, searchSource) {
        hideAll();
        const results = $("#search-results");
        const list = $("#tracks-list");
        results.classList.remove("hidden");
        _renderUnavailable();

        const visibleTracks = _isSectionEnabled("tracks") ? _applyServiceFiltersToTracks(tracks) : [];
        const visibleArtists = _isSectionEnabled("artists") ? _applyServiceFiltersToItems(artists) : [];
        const visibleAlbums = _isSectionEnabled("albums") ? _applyServiceFiltersToItems(albums) : [];

        const allEmpty = !visibleTracks.length && !visibleArtists.length && !visibleAlbums.length;
        if (allEmpty) {
            list.innerHTML = '<p class="text-muted">Waiting for results...</p>';
            return;
        }

        let html = "";

        // Artists
        if (visibleArtists.length) {
            html += _renderArtistsSection(visibleArtists, searchSource);
        } else if (_isSectionEnabled("artists") && _searchState && !_searchState.doneSections.has("artists")) {
            html += '<div class="results-section"><h3 class="results-heading">' + _chevronSvg + 'Artists<span class="section-count">...</span></h3></div>';
        }

        // Albums
        if (visibleAlbums.length) {
            html += _renderAlbumsSection(visibleAlbums, searchSource);
        } else if (_isSectionEnabled("albums") && _searchState && !_searchState.doneSections.has("albums")) {
            html += '<div class="results-section"><h3 class="results-heading">' + _chevronSvg + 'Albums<span class="section-count">...</span></h3></div>';
        }

        // Tracks
        if (visibleTracks.length) {
            html += _renderTracksSection(visibleTracks, searchSource);
        } else if (_isSectionEnabled("tracks") && _searchState && !_searchState.doneSections.has("tracks")) {
            html += '<div class="results-section"><h3 class="results-heading">' + _chevronSvg + 'Tracks<span class="section-count">...</span></h3></div>';
        }

        list.innerHTML = html;
    }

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

    async function loadMoreSearch() {
        // Search API is now single-call and non-paginated.
        return;
    }

    function renderSearchResults(tracks, artists, albums, youtubeTracks, deezerTracks, soundcloudTracks, searchSource) {
        hideAll();
        const results = $("#search-results");
        const list = $("#tracks-list");
        _renderUnavailable();
        const visibleTracks = _isSectionEnabled("tracks") ? _applyServiceFiltersToTracks(tracks) : [];
        const visibleArtists = _isSectionEnabled("artists") ? _applyServiceFiltersToItems(artists) : [];
        const visibleAlbums = _isSectionEnabled("albums") ? _applyServiceFiltersToItems(albums) : [];

        if (!visibleTracks.length && !visibleArtists.length && !visibleAlbums.length) {
            list.innerHTML = '<p class="text-muted">No results found.</p>';
            results.classList.remove("hidden");
            return;
        }
        results.classList.remove("hidden");
        let html = "";

        // Artists section
        if (visibleArtists.length) {
            html += _renderArtistsSection(visibleArtists, searchSource);
        }

        // Albums section
        if (visibleAlbums.length) {
            html += _renderAlbumsSection(visibleAlbums, searchSource);
        }

        // Tracks section
        if (visibleTracks.length) {
            html += _renderTracksSection(visibleTracks, searchSource);
        }

        list.innerHTML = html;
    }


    function appendSearchTracks(tracks, hasMore, searchSource) {
        // Legacy — now handled by per-section infinite scroll
        return;
    }

    // ── URL Resolve ─────────────────────────────────────────
    let _resolvedTrackDownloadContext = null;

    $("#btn-resolve").addEventListener("click", doResolve);
    urlInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") doResolve();
    });

    async function doResolve() {
        const url = urlInput.value.trim();
        if (!url) return;
        showLoading();
        try {
            const resp = await fetch(`/api/resolve?url=${encodeURIComponent(url)}`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const parsed = data.parsed || {};
            // If the URL resolves to an album, expand it into tracks
            if (parsed.type === "album") {
                try {
                    const albumResp = await fetch(`/api/resolve/album?url=${encodeURIComponent(url)}`);
                    const albumData = await albumResp.json();
                    if (albumData.tracks && albumData.tracks.length > 0) {
                        renderAlbumResults(url, albumData, data);
                        return;
                    }
                    toast(albumData.error || "Could not expand album tracks", "error");
                    showEmpty();
                    return;
                } catch (albumErr) {
                    toast("Failed to expand album: " + (albumErr.message || "unknown error"), "error");
                    showEmpty();
                    return;
                }
            }
            // If the URL resolves to a playlist, expand it into tracks
            if (parsed.type === "playlist") {
                try {
                    const plResp = await fetch(`/api/resolve/playlist?url=${encodeURIComponent(url)}`);
                    const plData = await plResp.json();
                    if (plData.tracks && plData.tracks.length > 0) {
                        renderPlaylistResults(url, plData, data);
                        return;
                    }
                    toast(plData.error || "Could not expand playlist tracks", "error");
                    showEmpty();
                    return;
                } catch (plErr) {
                    toast("Failed to expand playlist: " + (plErr.message || "unknown error"), "error");
                    showEmpty();
                    return;
                }
            }
            renderResolveResults(url, data);
        } catch (e) {
            toast(e.message, "error");
            showEmpty();
        }
    }

    function renderAlbumResults(url, albumData, resolveData) {
        hideAll();
        const card = $("#resolve-results");
        card.classList.remove("hidden");

        const tracks = albumData.tracks || [];
        const firstTrack = tracks[0] || {};
        const albumName = firstTrack.album || "";
        const artistName = firstTrack.artist || "";
        const coverUrl = firstTrack.cover_url || "";

        let html = '';
        if (albumName || artistName) {
            html += `<div class="info-row" style="margin-bottom:8px"><strong>Album:</strong> ${esc(albumName)}</div>`;
            html += `<div class="info-row" style="margin-bottom:8px"><strong>Artist:</strong> ${esc(artistName)}</div>`;
            html += `<div class="info-row" style="margin-bottom:12px"><strong>Tracks:</strong> ${tracks.length}</div>`;
        }
        html += `<button class="btn-primary" style="margin-bottom:12px" onclick="window._sfDownloadAlbumTracks()">Download All (${tracks.length} tracks)</button>`;
        html += '<div style="max-height:400px;overflow-y:auto">';
        tracks.forEach((t, i) => {
            html += `<div style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--border, #333)">`;
            html += `<span>${i+1}. ${esc(t.title || 'Unknown')} — ${esc(t.artist || '')}</span>`;
            html += `<button class="btn-ghost" style="font-size:12px;padding:2px 8px" onclick="window.sfDownload('${escJs(t.url || '')}','${escJs(t.isrc || '')}','${escJs(t.title || '')}','${escJs(t.artist || '')}','${escJs(t.album || '')}','${escJs(t.cover_url || '')}',${jsNum(t.duration_ms)},${jsNum(t.track_number)},${jsNum(t.total_tracks)},${jsNum(t.disc_number)},'${escJs(t.year || '')}')">Download</button>`;
            html += `</div>`;
        });
        html += '</div>';

        $("#platform-list").innerHTML = "";
        $("#resolve-actions").innerHTML = html;

        // Store tracks for "Download All" button
        window._albumTracksCache = tracks;
        window._sfDownloadAlbumTracks = async function() {
            const tks = window._albumTracksCache || [];
            if (!tks.length) return;
            try {
                const resp = await fetch("/api/download/batch", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ tracks: tks }),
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
        hideAll();
        const card = $("#resolve-results");
        card.classList.remove("hidden");

        const tracks = playlistData.tracks || [];
        const platform = playlistData.platform || "";
        const firstTrack = tracks[0] || {};
        const coverUrl = firstTrack.cover_url || "";

        let html = '';
        html += `<div class="info-row" style="margin-bottom:8px"><strong>Playlist</strong> · ${esc(platform)} · ${tracks.length} tracks</div>`;
        html += `<button class="btn-primary" style="margin-bottom:12px" onclick="window._sfDownloadPlaylistTracks()">Download All (${tracks.length} tracks)</button>`;
        html += '<div style="max-height:400px;overflow-y:auto">';
        tracks.forEach((t, i) => {
            html += `<div style="display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-bottom:1px solid var(--border, #333)">`;
            html += `<span>${i+1}. ${esc(t.title || 'Unknown')} — ${esc(t.artist || '')}</span>`;
            html += `<button class="btn-ghost" style="font-size:12px;padding:2px 8px" onclick="window.sfDownload('${escJs(t.url || '')}','${escJs(t.isrc || '')}','${escJs(t.title || '')}','${escJs(t.artist || '')}','${escJs(t.album || '')}','${escJs(t.cover_url || '')}',${jsNum(t.duration_ms)},${jsNum(t.track_number)},${jsNum(t.total_tracks)},${jsNum(t.disc_number)},'${escJs(t.year || '')}')">Download</button>`;
            html += `</div>`;
        });
        html += '</div>';

        $("#platform-list").innerHTML = "";
        $("#resolve-actions").innerHTML = html;

        window._playlistTracksCache = tracks;
        window._sfDownloadPlaylistTracks = async function() {
            const tks = window._playlistTracksCache || [];
            if (!tks.length) return;
            try {
                const resp = await fetch("/api/download/batch", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ tracks: tks }),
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
            { key: "apple", name: "Apple Music (metadata only)", url: data.apple_url },
        ];

        $("#platform-list").innerHTML = platforms.map((p) => {
            const avail = p.url || p.available;
            return `
                <div class="platform-item ${avail ? 'available' : 'unavailable'}" data-platform="${p.key}" data-url="${esc(p.url || '')}">
                    <span class="platform-name">${p.name}</span>
                    <span class="platform-status">${avail ? '✓' : '✕'}</span>
                </div>`;
        }).join("");

        // Add click handler for platform selection
        $("#platform-list").querySelectorAll(".platform-item.available").forEach((el) => {
            if (el.dataset.platform === "apple") {
                el.title = "Apple Music provides metadata only; choose another download source";
                return;
            }
            el.style.cursor = "pointer";
            el.addEventListener("click", () => {
                $("#platform-list").querySelectorAll(".platform-item").forEach((e) => e.style.outline = "");
                el.style.outline = "2px solid var(--primary)";
                el.style.outlineOffset = "2px";
                window._selectedPlatform = el.dataset.platform;
                window._selectedUrl = el.dataset.url;
            });
        });

        const isrc = data.isrc || "";
        const parsed = data.parsed || {};
        const title = data.title || parsed.title || "";
        const artist = data.artist || parsed.artist || "";
        const album = data.album || "";
        const isPlaylist = parsed.type === "playlist" || /playlist/.test(url);
        const isAlbum = parsed.type === "album";
        let actionsHtml = '';
        if (isrc) {
            actionsHtml += `<div class="info-row"><strong>ISRC:</strong> ${esc(isrc)}</div>`;
        }
        if (title || artist) {
            actionsHtml += `<div class="info-row"><strong>Track:</strong> ${esc(title)}</div>`;
            actionsHtml += `<div class="info-row"><strong>Artist:</strong> ${esc(artist)}</div>`;
        }
        if (data.metadata_error) {
            actionsHtml += `<div class="info-row text-danger">Metadata lookup failed: ${esc(data.metadata_error)}</div>`;
        }
        // Playlist download button
        if (isPlaylist) {
            const src = parsed.platform === "spotify" ? "spotify" : "apple_music";
            actionsHtml += `<button class="btn-primary" style="margin-top:12px" onclick="window.sfDownloadPlaylist('${escJs(url)}','${escJs(src)}')">Download Playlist</button>`;
        } else if (isAlbum) {
            // Album URL reached renderResolveResults (album expansion likely failed) — try again via download/album
            const albumId = parsed.id || "";
            const src = parsed.platform || "qobuz";
            actionsHtml += `<button class="btn-primary" style="margin-top:12px" onclick="window.sfDownloadAlbum('${escJs(albumId)}','${escJs(src)}','${escJs(album)}','${escJs(artist)}','')">Download Album</button>`;
        } else {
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
            actionsHtml += `<button class="btn-primary" style="margin-top:12px" onclick="window.sfDownloadResolvedTrack()">Download Track</button>`;
        }
        $("#resolve-actions").innerHTML = actionsHtml;
    }

    window.sfDownloadResolvedTrack = function () {
        const ctx = _resolvedTrackDownloadContext || {};
        const dlUrl = (window._selectedUrl || ctx.fallbackUrl || "").trim();
        if (!dlUrl && !ctx.isrc) {
            toast("No downloadable source URL found for this track", "error");
            return;
        }
        window.sfDownload(
            dlUrl, ctx.isrc || "", ctx.title || "", ctx.artist || "", ctx.album || "",
            ctx.coverUrl || "", ctx.durationMs || 0, 0, 0, 0, ctx.year || "",
            window._selectedPlatform || ""
        );
    };

    // ── Download ────────────────────────────────────────────
    window.sfDownload = async function (url, isrc, title, artist, album, cover, durationMs, trackNumber, totalTracks, discNumber, year, source) {
        try {
            const resp = await fetch("/api/download", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ url, isrc, title, artist, album, cover_url: cover, duration_ms: durationMs, track_number: trackNumber || 0, total_tracks: totalTracks || 0, disc_number: discNumber || 0, year: year || "", source: source || "" }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast(`"${title || url || isrc}" added to queue`, "success");
            updateQueueBadge();
        } catch (e) {
            toast(e.message, "error");
        }
    };

    window.sfDownloadAlbum = async function (albumId, source, album, artist, coverUrl) {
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

    window.sfDownloadPlaylist = async function (playlistUrl, source) {
        if (!playlistUrl) {
            toast("Missing playlist URL", "error");
            return;
        }
        try {
            const resp = await fetch("/api/download/playlist", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    url: playlistUrl,
                    source: source || "apple_music",
                }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast(`Queued ${data.count || 0} playlist tracks`, "success");
            updateQueueBadge();
        } catch (e) {
            toast(e.message, "error");
        }
    };

    window.sfOpenDetailModal = async function (kind, id, source, title, subtitle, coverUrl) {
        const modal = $("#detail-modal");
        const coverEl = $("#detail-modal-cover");
        const titleEl = $("#detail-modal-title");
        const subtitleEl = $("#detail-modal-subtitle");
        const bodyEl = $("#detail-modal-body");

        titleEl.textContent = title || (kind === "album" ? "Album" : "Artist");
        subtitleEl.textContent = subtitle || "";
        coverEl.src = coverUrl || "";
        coverEl.style.borderRadius = kind === "artist" ? "50%" : "var(--radius)";
        bodyEl.innerHTML = '<p class="text-muted">Loading details...</p>';
        modal.classList.remove("hidden");
        document.body.style.overflow = "hidden";

        try {
            const qs = new URLSearchParams({ kind, id, source });
            const resp = await fetch(`/api/search/expand?${qs.toString()}`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            bodyEl.innerHTML = renderExpandItems(kind, data.items || [], source);
        } catch (e) {
            bodyEl.innerHTML = `<p class="text-danger">${esc(e.message)}</p>`;
            toast(e.message, "error");
        }
    };

    window.sfCloseDetailModal = function () {
        $("#detail-modal").classList.add("hidden");
        document.body.style.overflow = "";
    };

    // Close detail or section modal on Escape
    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            if (!$("#detail-modal").classList.contains("hidden")) {
                window.sfCloseDetailModal();
            } else if (!$("#section-modal").classList.contains("hidden")) {
                window.sfCloseSectionModal();
            }
        }
    });

    // Keep legacy function for backward compat but redirect to modal
    window.sfToggleSearchExpand = async function (btn, kind, id, source) {
        window.sfOpenDetailModal(kind, id, source, '', '', '');
    };

    function renderExpandItems(kind, items, source) {
        if (!items.length) {
            return '<p class="text-muted">No details available.</p>';
        }
        if (kind === "album") {
            return `<div class="expand-list">${items.map((t) => `
                <div class="expand-row">
                    <span class="expand-index">${t.track_number ? esc(String(t.track_number).padStart(2, "0")) : "--"}</span>
                    <span class="expand-main">${esc(t.title || "Untitled")}${t.artist ? ` <span class="text-muted">- ${esc(t.artist)}</span>` : ""}</span>
                    <span class="expand-time">${fmtDuration(t.duration_ms || 0)}</span>
                    <span class="expand-action">
                        <button class="btn-ghost" onclick="window.sfDownload('${escJs(t.url || '')}','${escJs(t.isrc || '')}','${escJs(t.title || '')}','${escJs(t.artist || '')}','${escJs(t.album || '')}','${escJs(t.cover_url || '')}',${jsNum(t.duration_ms)},${jsNum(t.track_number)},${jsNum(t.total_tracks)},${jsNum(t.disc_number)},'${escJs(t.year || '')}')">Download</button>
                    </span>
                </div>
            `).join("")}</div>`;
        }

        return `<div class="expand-list">${items.map((al) => `
            <div class="expand-row">
                <span class="expand-index"></span>
                <span class="expand-main">${esc(al.title || "Untitled")}${al.release_date ? ` <span class="text-muted">(${esc(String(al.release_date).substring(0, 4))})</span>` : ""}</span>
                <span class="expand-time">${al.tracks_count ? `${esc(al.tracks_count)} tracks` : ""}</span>
                <span class="expand-action">
                    <button class="btn-ghost" onclick="window.sfOpenDetailModal('album','${escJs(al.id || '')}','${escJs(al.source || source || 'qobuz')}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">View</button>
                    <button class="btn-ghost" onclick="window.sfDownloadAlbum('${escJs(al.id || '')}','${escJs(al.source || source || 'qobuz')}','${escJs(al.title || '')}','${escJs(al.artist || '')}','${escJs(al.cover_url || '')}')">Download Album</button>
                </span>
            </div>
        `).join("")}</div>`;
    }

    // ── File Manager ────────────────────────────────────────
    let filesSearchState = {
        active: false,
        criteria: { q: "", title: "", artist: "", album: "", year: "" },
        offset: 0,
        loading: false,
        hasMore: false,
    };

    $("#btn-load-files").addEventListener("click", loadFiles);
    $("#btn-search-files").addEventListener("click", searchFiles);
    $("#btn-clear-files-search").addEventListener("click", clearFilesSearch);
    $("#btn-preview-rename").addEventListener("click", previewRename);
    $("#btn-rename").addEventListener("click", doRename);
    $("#btn-delete-files").addEventListener("click", deleteSelectedFiles);

    ["#files-search-q", "#files-search-title", "#files-search-artist", "#files-search-album", "#files-search-year"].forEach((selector) => {
        const el = $(selector);
        if (!el) return;
        el.addEventListener("keydown", (e) => {
            if (e.key === "Enter") searchFiles();
        });
    });

    function getFileSearchCriteria() {
        return {
            q: $("#files-search-q")?.value.trim() || "",
            title: $("#files-search-title")?.value.trim() || "",
            artist: $("#files-search-artist")?.value.trim() || "",
            album: $("#files-search-album")?.value.trim() || "",
            year: $("#files-search-year")?.value.trim() || "",
        };
    }

    function hasFileSearchCriteria(criteria) {
        return !!(criteria.q || criteria.title || criteria.artist || criteria.album || criteria.year);
    }

    function buildFileSearchQuery(path, criteria, offset = 0, limit = 50) {
        const params = new URLSearchParams({
            path,
            offset: String(offset),
            limit: String(limit),
        });
        Object.entries(criteria).forEach(([key, val]) => {
            if (val) params.set(key, val);
        });
        return `/api/files/search?${params.toString()}`;
    }

    function renderFileMetaSummary(file) {
        const m = file.metadata || {};
        const parts = [];
        if (m.artist) parts.push(`Artist: ${esc(m.artist)}`);
        if (m.title) parts.push(`Title: ${esc(m.title)}`);
        if (m.album) parts.push(`Album: ${esc(m.album)}`);
        if (m.year) parts.push(`Year: ${esc(String(m.year))}`);
        const matched = Array.isArray(file.matched_fields) && file.matched_fields.length
            ? `<span class="file-match-fields">Matched: ${esc(file.matched_fields.join(", "))}</span>`
            : "";
        if (!parts.length && !matched) return "";
        const line = parts.join(" · ");
        return `<span class="file-meta-line">${line}${line && matched ? " · " : ""}${matched}</span>`;
    }

    function renderFileRow(file, index) {
        return `
            <div class="file-row">
                <label class="checkbox-label" style="flex-shrink:0">
                    <input type="checkbox" class="file-check" data-index="${index}" >
                </label>
                <span class="file-icon">♪</span>
                <span class="file-name-wrap">
                    <span class="file-name" onclick="window.sfShowFileMeta('${escJs(file.path)}')" style="cursor:pointer">${esc(file.name)}</span>
                    ${renderFileMetaSummary(file)}
                </span>
                <span class="file-size">${fmtSize(file.size)}</span>
            </div>
        `;
    }

    async function loadFiles() {
        const path = $("#files-path").value.trim();
        if (!path) return;
        try {
            _unwatchSentinel("files-sentinel");
            filesSearchState.active = false;
            filesState = { path, offset: 0, loading: false, hasMore: false };
            loadedAudioFiles = [];
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(path)}&offset=0&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            loadedAudioFiles = files.map((f) => f.path);
            filesState.offset = files.length;
            filesState.hasMore = data.has_more;
            renderFilesList(files);
            if (filesState.hasMore) _watchSentinel("files-sentinel", loadMoreFiles);
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function searchFiles() {
        const path = $("#files-path").value.trim();
        if (!path) {
            toast("Enter a directory path first", "error");
            return;
        }

        const criteria = getFileSearchCriteria();
        if (!hasFileSearchCriteria(criteria)) {
            toast("Enter at least one search term or metadata filter", "error");
            return;
        }

        try {
            _unwatchSentinel("files-sentinel");
            loadedAudioFiles = [];
            filesState.path = path;
            filesSearchState = {
                active: true,
                criteria,
                offset: 0,
                loading: false,
                hasMore: false,
            };

            const resp = await fetch(buildFileSearchQuery(path, criteria, 0, 50));
            const data = await resp.json();
            if (data.error) throw new Error(data.error);

            const files = data.files || [];
            loadedAudioFiles = files.map((f) => f.path);
            filesSearchState.offset = files.length;
            filesSearchState.hasMore = data.has_more;
            renderFilesList(files);
            if (filesSearchState.hasMore) _watchSentinel("files-sentinel", loadMoreFileSearch);
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function clearFilesSearch() {
        ["#files-search-q", "#files-search-title", "#files-search-artist", "#files-search-album", "#files-search-year"].forEach((selector) => {
            const el = $(selector);
            if (el) el.value = "";
        });
        filesSearchState.active = false;
        if (filesState.path || $("#files-path").value.trim()) {
            await loadFiles();
        }
    }

    async function loadMoreFiles() {
        if (filesSearchState.active || filesState.loading || !filesState.hasMore) return;
        filesState.loading = true;
        const sentinel = $("#files-sentinel");
        if (sentinel) sentinel.textContent = "Loading more...";
        try {
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(filesState.path)}&offset=${filesState.offset}&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            const startIndex = loadedAudioFiles.length;
            loadedAudioFiles.push(...files.map((f) => f.path));
            filesState.offset += files.length;
            filesState.hasMore = data.has_more;
            appendFilesList(files, startIndex, loadMoreFiles, filesState.hasMore);
        } catch (e) {
            toast(e.message, "error");
        } finally {
            filesState.loading = false;
        }
    }

    async function loadMoreFileSearch() {
        if (!filesSearchState.active || filesSearchState.loading || !filesSearchState.hasMore) return;
        filesSearchState.loading = true;
        const sentinel = $("#files-sentinel");
        if (sentinel) sentinel.textContent = "Loading more...";
        try {
            const resp = await fetch(buildFileSearchQuery(filesState.path, filesSearchState.criteria, filesSearchState.offset, 50));
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            const startIndex = loadedAudioFiles.length;
            loadedAudioFiles.push(...files.map((f) => f.path));
            filesSearchState.offset += files.length;
            filesSearchState.hasMore = data.has_more;
            appendFilesList(files, startIndex, loadMoreFileSearch, filesSearchState.hasMore);
        } catch (e) {
            toast(e.message, "error");
        } finally {
            filesSearchState.loading = false;
        }
    }

    function appendFilesList(files, startIndex, moreCallback, hasMore) {
        const list = $("#files-list");
        _unwatchSentinel("files-sentinel");
        const sentinel = $("#files-sentinel");
        if (sentinel) sentinel.remove();
        list.insertAdjacentHTML("beforeend", files.map((f, i) => renderFileRow(f, startIndex + i)).join(""));

        // Add event listeners to newly added checkboxes
        const newCheckboxes = list.querySelectorAll('.file-check:not([data-listeners="1"])');
        newCheckboxes.forEach((cb) => {
            cb.addEventListener("change", updateFileButtonStates);
            cb.setAttribute("data-listeners", "1");
        });

        if (hasMore) {
            list.insertAdjacentHTML("beforeend", '<div id="files-sentinel" class="load-sentinel"></div>');
            _watchSentinel("files-sentinel", moreCallback);
        }

        updateFileButtonStates();
    }

    function renderFilesList(files) {
        const list = $("#files-list");
        if (!files.length) {
            list.innerHTML = '<p class="text-muted">No matching audio files found.</p>';
            updateFileButtonStates();
            return;
        }

        const hasMore = filesSearchState.active ? filesSearchState.hasMore : filesState.hasMore;
        const moreCallback = filesSearchState.active ? loadMoreFileSearch : loadMoreFiles;
        list.innerHTML = `<div class="file-row file-select-all">
                <label class="checkbox-label"><input type="checkbox" id="select-all-files"> <strong>Select All</strong></label>
            </div>` +
            files.map((f, i) => renderFileRow(f, i)).join("") +
            (hasMore ? '<div id="files-sentinel" class="load-sentinel"></div>' : "");

        // Select-all toggle
        $("#select-all-files").addEventListener("change", (e) => {
            $$(".file-check").forEach((cb) => cb.checked = e.target.checked);
            updateFileButtonStates();
        });

        // Enable rename/delete buttons when files are checked
        $$(".file-check").forEach((cb) => {
            cb.addEventListener("change", updateFileButtonStates);
            cb.setAttribute("data-listeners", "1");
        });

        if (hasMore) _watchSentinel("files-sentinel", moreCallback);
        updateFileButtonStates();
    }
    
    function updateFileButtonStates() {
        const selected = getSelectedFiles();
        $("#btn-rename").disabled = selected.length === 0;
        $("#btn-delete-files").disabled = selected.length === 0;
    }

    function getSelectedFiles() {
        const checks = $$("#files-list .file-check");
        const selected = [];
        checks.forEach((cb) => {
            if (cb.checked) selected.push(loadedAudioFiles[parseInt(cb.dataset.index)]);
        });
        return selected;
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
            const detail = $("#file-detail");
            detail.classList.remove("hidden");
            detail.innerHTML = `
                <h3>${esc(data.title || 'Unknown')}</h3>
                <div class="meta-grid">
                    <div><strong>Artist:</strong> ${esc(data.artist)}</div>
                    <div><strong>Album:</strong> ${esc(data.album)}</div>
                    <div><strong>Track:</strong> ${esc(data.track_number || '-')}</div>
                    <div><strong>Disc:</strong> ${esc(data.disc_number || '-')}</div>
                    <div><strong>Year:</strong> ${esc(data.year || '-')}</div>
                </div>`;
        } catch (e) {
            toast(e.message, "error");
        }
    };

    async function previewRename() {
        const selected = getSelectedFiles();
        if (!selected.length) { toast("Select files first", "error"); return; }
        const fmt = $("#rename-format").value.trim();
        try {
            const resp = await fetch("/api/files/rename/preview", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, format: fmt }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const el = $("#rename-preview");
            el.classList.remove("hidden");
            el.innerHTML = '<table class="rename-table"><thead><tr><th>Current</th><th>New Name</th></tr></thead><tbody>' +
                data.map((p) => `<tr><td>${esc(p.old_name)}</td><td>${p.error ? '<span class="text-danger">' + esc(p.error) + '</span>' : esc(p.new_name)}</td></tr>`).join('') +
                '</tbody></table>';
            $("#btn-rename").disabled = false;
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function doRename() {
        const selected = getSelectedFiles();
        if (!selected.length) return;
        const fmt = $("#rename-format").value.trim();
        try {
            const resp = await fetch("/api/files/rename", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected, format: fmt }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const success = data.filter((r) => r.success).length;
            const errors = data.filter((r) => r.error).length;
            toast(
                `Renamed ${success}/${data.length} files${errors ? `; ${errors} operation(s) reported errors` : ""}`,
                errors ? "error" : "success"
            );
            $("#file-detail").classList.add("hidden");
            $("#file-detail").innerHTML = "";
            loadFiles(); // refresh
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function deleteSelectedFiles() {
        const selected = getSelectedFiles();
        if (!selected.length) { toast("Select files first", "error"); return; }
        
        // Confirmation dialog
        const count = selected.length;
        const msg = `Delete ${count} file${count > 1 ? 's' : ''}? This cannot be undone.`;
        if (!confirm(msg)) return;

        try {
            const resp = await fetch("/api/files/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: selected }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const success = data.filter((r) => r.success).length;
            toast(`Deleted ${success}/${data.length} files`, "success");
            loadFiles(); // refresh
        } catch (e) {
            toast(e.message, "error");
        }
    }

    // ── Analysis ────────────────────────────────────────────
    let analysisFiles = [];
    $("#btn-load-analysis").addEventListener("click", loadAnalysisFiles);
    $("#btn-analyze-selected").addEventListener("click", analyzeSelectedFiles);

    async function loadAnalysisFiles() {
        const path = $("#analysis-path").value.trim();
        if (!path) return;
        try {
            _unwatchSentinel('analysis-sentinel');
            analysisState = { path, offset: 0, loading: false, hasMore: false };
            analysisFiles = [];
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(path)}&offset=0&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            analysisFiles = files.map((f) => f.path);
            analysisState.offset = files.length;
            analysisState.hasMore = data.has_more;
            renderAnalysisFiles(files);
            if (analysisState.hasMore) _watchSentinel('analysis-sentinel', loadMoreAnalysisFiles);
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function loadMoreAnalysisFiles() {
        if (analysisState.loading || !analysisState.hasMore) return;
        analysisState.loading = true;
        const sentinel = $('#analysis-sentinel');
        if (sentinel) sentinel.textContent = 'Loading more\u2026';
        try {
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(analysisState.path)}&offset=${analysisState.offset}&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            const startIndex = analysisFiles.length;
            analysisFiles.push(...files.map((f) => f.path));
            analysisState.offset += files.length;
            analysisState.hasMore = data.has_more;
            appendAnalysisFiles(files, startIndex);
        } catch (e) {
            toast(e.message, "error");
        } finally {
            analysisState.loading = false;
        }
    }

    function appendAnalysisFiles(files, startIndex) {
        const list = $("#analysis-files");
        _unwatchSentinel('analysis-sentinel');
        const sentinel = $('#analysis-sentinel');
        if (sentinel) sentinel.remove();
        list.insertAdjacentHTML('beforeend', files.map((f, i) => `
            <div class="file-row">
                <label class="checkbox-label" style="flex-shrink:0">
                    <input type="checkbox" class="analysis-check" data-index="${startIndex + i}" >
                </label>
                <span class="file-icon">♪</span>
                <span class="file-name">${esc(f.name)}</span>
                <span class="file-size">${fmtSize(f.size)}</span>
            </div>
        `).join(''));
        if (analysisState.hasMore) {
            list.insertAdjacentHTML('beforeend', '<div id="analysis-sentinel" class="load-sentinel"></div>');
            _watchSentinel('analysis-sentinel', loadMoreAnalysisFiles);
        }
    }

    function renderAnalysisFiles(files) {
        const list = $("#analysis-files");
        if (!files.length) {
            list.innerHTML = '<p class="text-muted">No audio files found.</p>';
            return;
        }
        list.innerHTML = `<div class="file-row file-select-all">
                <label class="checkbox-label"><input type="checkbox" id="select-all-analysis"> <strong>Select All</strong></label>
            </div>` +
            files.map((f, i) => `
            <div class="file-row">
                <label class="checkbox-label" style="flex-shrink:0">
                    <input type="checkbox" class="analysis-check" data-index="${i}">
                </label>
                <span class="file-icon">♪</span>
                <span class="file-name">${esc(f.name)}</span>
                <span class="file-size">${fmtSize(f.size)}</span>
            </div>
        `).join("") + (analysisState.hasMore ? '<div id="analysis-sentinel" class="load-sentinel"></div>' : '');

        $("#select-all-analysis").addEventListener("change", (e) => {
            $$(".analysis-check").forEach((cb) => cb.checked = e.target.checked);
        });

        $("#btn-analyze-selected").disabled = false;
    }

    function getSelectedAnalysisFiles() {
        const checks = $$("#analysis-files .analysis-check");
        const selected = [];
        checks.forEach((cb) => {
            if (cb.checked) selected.push(analysisFiles[parseInt(cb.dataset.index)]);
        });
        return selected;
    }

    async function analyzeSelectedFiles() {
        const selected = getSelectedAnalysisFiles();
        if (!selected.length) { toast("Select files first", "error"); return; }
        toast("Analyzing files...", "");
        try {
            const resp = await fetch("/api/analysis/batch", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ paths: selected }),
            });
            const results = await resp.json();
            renderAnalysisResults(results);
            toast(`Analyzed ${results.length} files`, "success");
        } catch (e) {
            toast(e.message, "error");
        }
    }

    function renderAnalysisResults(results) {
        const el = $("#analysis-results");
        el.classList.remove("hidden");
        el.innerHTML = `<table class="rename-table"><thead><tr><th>File</th><th>Codec</th><th>Sample Rate</th><th>Bit Depth</th><th>Channels</th><th>Duration</th><th>Size</th></tr></thead><tbody>` +
            results.map((r) => {
                if (r.error) {
                    return `<tr><td>${esc(r.file_path)}</td><td colspan="6" class="text-danger">${esc(r.error)}</td></tr>`;
                }
                return `<tr>
                    <td>${esc(r.file_name)}</td>
                    <td>${esc(r.codec || '-')}</td>
                    <td>${r.sample_rate ? esc(r.sample_rate) + ' Hz' : '-'}</td>
                    <td>${esc(r.bit_depth || '-')}</td>
                    <td>${esc(r.channels || '-')}</td>
                    <td>${r.duration ? esc(r.duration) + 's' : '-'}</td>
                    <td>${fmtSize(r.file_size)}</td>
                </tr>`;
            }).join("") +
            `</tbody></table>`;
    }

    // ── Resample ────────────────────────────────────────────
    $("#btn-load-resample").addEventListener("click", loadResampleFiles);
    $("#btn-resample").addEventListener("click", doResample);
    $("#btn-schedule-resample").addEventListener("click", scheduleResample);

    async function loadResampleFiles() {
        const dir = $("#resample-dir").value.trim();
        if (!dir) return;
        try {
            _unwatchSentinel('resample-sentinel');
            resampleState = { path: dir, offset: 0, loading: false, hasMore: false };
            resampleFiles = [];
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(dir)}&offset=0&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            resampleFiles = files.map((f) => f.path);
            resampleState.offset = files.length;
            resampleState.hasMore = data.has_more;
            // Get info for first page
            const infoResp = await fetch("/api/resample/info", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ paths: resampleFiles }),
            });
            const info = await infoResp.json();
            const el = $("#resample-files");
            el.innerHTML = info.map((f) => `
                <div class="file-row">
                    <span class="file-icon">♪</span>
                    <span class="file-name">${esc(f.path.split('/').pop())}</span>
                    <span class="file-size">${f.sample_rate ? esc(f.sample_rate) + 'Hz' : '-'} / ${f.bits_per_sample ? esc(f.bits_per_sample) + 'bit' : '-'}</span>
                </div>
            `).join("") + (resampleState.hasMore ? '<div id="resample-sentinel" class="load-sentinel"></div>' : '');
            $("#btn-resample").disabled = false;
            $("#btn-schedule-resample").disabled = false;
            if (resampleState.hasMore) _watchSentinel('resample-sentinel', loadMoreResampleFiles);
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function loadMoreResampleFiles() {
        if (resampleState.loading || !resampleState.hasMore) return;
        resampleState.loading = true;
        const sentinel = $('#resample-sentinel');
        if (sentinel) sentinel.textContent = 'Loading more\u2026';
        try {
            const resp = await fetch(`/api/files/audio?path=${encodeURIComponent(resampleState.path)}&offset=${resampleState.offset}&limit=50`);
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const files = data.files || [];
            const newPaths = files.map((f) => f.path);
            resampleFiles.push(...newPaths);
            resampleState.offset += files.length;
            resampleState.hasMore = data.has_more;
            const infoResp = await fetch("/api/resample/info", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ paths: newPaths }),
            });
            const info = await infoResp.json();
            const el = $("#resample-files");
            _unwatchSentinel('resample-sentinel');
            const sentinel2 = $('#resample-sentinel');
            if (sentinel2) sentinel2.remove();
            el.insertAdjacentHTML('beforeend', info.map((f) => `
                <div class="file-row">
                    <span class="file-icon">♪</span>
                    <span class="file-name">${esc(f.path.split('/').pop())}</span>
                    <span class="file-size">${f.sample_rate ? esc(f.sample_rate) + 'Hz' : '-'} / ${f.bits_per_sample ? esc(f.bits_per_sample) + 'bit' : '-'}</span>
                </div>
            `).join(''));
            if (resampleState.hasMore) {
                el.insertAdjacentHTML('beforeend', '<div id="resample-sentinel" class="load-sentinel"></div>');
                _watchSentinel('resample-sentinel', loadMoreResampleFiles);
            }
        } catch (e) {
            toast(e.message, "error");
        } finally {
            resampleState.loading = false;
        }
    }

    async function doResample() {
        if (!resampleFiles.length) return;
        const rate = $("#resample-rate").value;
        const bits = $("#resample-bits").value;
        const deleteOriginal = $("#resample-delete-original").checked;
        if (!rate && !bits) { toast("Select sample rate or bit depth", "error"); return; }
        toast("Resampling started...", "");
        try {
            const resp = await fetch("/api/resample", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ files: resampleFiles, sample_rate: rate, bit_depth: bits, delete_original: deleteOriginal }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            const success = data.filter((r) => r.success).length;
            const skipped = data.filter((r) => r.skipped).length;
            const deleted = data.filter((r) => r.original_deleted).length;
            const el = $("#resample-result");
            el.classList.remove("hidden");
            let msg = `<p class="text-muted">Resampled ${success}/${data.length} files successfully.`;
            if (skipped > 0) msg += ` Skipped ${skipped} file${skipped > 1 ? 's' : ''} (already resampled/target format).`;
            if (deleteOriginal && deleted > 0) msg += ` Deleted ${deleted} original files.`;
            msg += '</p>';
            el.innerHTML = msg;
            toast(`Resampled ${success}/${data.length} files${skipped > 0 ? `, skipped ${skipped}` : ''}${deleteOriginal && deleted > 0 ? ` and deleted ${deleted} originals` : ''}`, "success");
        } catch (e) {
            toast(e.message, "error");
        }
    }

    async function scheduleResample() {
        if (!resampleFiles.length) {
            toast("Load files first", "error");
            return;
        }
        const rate = $("#resample-rate").value;
        const bits = $("#resample-bits").value;
        const runAt = $("#resample-schedule-at").value;
        const name = $("#resample-schedule-name").value.trim() || "Scheduled Remux";
        if (!rate && !bits) { toast("Select sample rate or bit depth", "error"); return; }
        if (!runAt) { toast("Choose a schedule time", "error"); return; }

        try {
            const resp = await fetch("/api/resample/schedule", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    files: resampleFiles,
                    sample_rate: rate,
                    bit_depth: bits,
                    run_at: runAt,
                    name,
                }),
            });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);
            toast("Scheduled remux created", "success");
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
            el.innerHTML = '<p class="text-muted">No scheduled remux jobs.</p>';
            return;
        }
        el.innerHTML = scheduledResampleJobs.map((j) => {
            const when = j.run_at ? new Date(j.run_at * 1000).toLocaleString() : "-";
            return `<div class="schedule-row">
                <div class="schedule-main">
                    <div class="track-title">${esc(j.name || "Scheduled Remux")}</div>
                    <div class="track-meta"><span>${esc(j.status || "scheduled")}</span> <span>${esc(when)}</span> <span>${jsNum((j.files || []).length)} files</span></div>
                    ${j.error ? `<div class="text-danger">${esc(j.error)}</div>` : ""}
                </div>
                <div class="track-actions">
                    ${j.status === "running" ? "" : `<button class="btn-ghost" onclick="window.sfDeleteScheduledResample('${escJs(j.id)}')">Delete</button>`}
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
    $("#btn-clear-history").addEventListener("click", async () => {
        await fetch("/api/history/downloads/clear", { method: "POST" });
        await fetch("/api/history/operations/clear", { method: "POST" });
        loadHistory();
    });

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
            if (!allItems.length) {
                el.innerHTML = '<p class="text-muted">No history yet.</p>';
                return;
            }
            el.innerHTML = allItems.map((h) => {
                if (h._type === "operation") {
                    const files = JSON.parse(h.files || "[]");
                    return `<div class="track-row">
                        <div class="track-info">
                            <div class="track-title">${esc(h.operation)}</div>
                            <div class="track-artist">${esc(files.length)} file${files.length !== 1 ? 's' : ''}</div>
                            ${h.details ? `<div class="track-meta">${esc(h.details)}</div>` : ''}
                        </div>
                        <span class="track-duration">${esc(h.operation)}</span>
                    </div>`;
                }
                return `<div class="track-row">
                    <img class="track-cover" src="${esc(h.cover_url || '')}" alt=""
                         onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2248%22 height=%2248%22><rect fill=%22%23262626%22 width=%2248%22 height=%2248%22/></svg>'">
                    <div class="track-info">
                        <div class="track-title">${esc(h.title || h.url || 'Unknown')}</div>
                        <div class="track-artist">${esc(h.artist)}${h.source ? ' · via ' + esc(h.source) : ''}</div>
                        ${h.path ? `<div class="track-meta">${esc(h.path)}</div>` : ''}
                    </div>
                    <span class="track-duration">${esc(h.quality)} ${esc(h.format)}</span>
                </div>`;
            }).join("");
        } catch (e) { /* ignore */ }
    }

    // ── Queue Modal ─────────────────────────────────────────
    $("#btn-queue").addEventListener("click", async () => {
        queueModal.classList.remove("hidden");
        await refreshQueue();
    });
    $("#btn-close-queue").addEventListener("click", () => queueModal.classList.add("hidden"));
    queueModal.querySelector(".modal-overlay").addEventListener("click", () => queueModal.classList.add("hidden"));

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

        const cooledDown = (providers || []).filter((provider) => provider.status === "cooldown");
        if (!cooledDown.length) {
            panel.classList.add("hidden");
            list.innerHTML = "";
            return;
        }

        panel.classList.remove("hidden");
        list.innerHTML = cooledDown.map((provider) => {
            const retry = formatRetryAfter(provider.retry_after_seconds || 0);
            const detail = provider.last_error ? `<span class="provider-pill-detail">${esc(provider.last_error)}</span>` : "";
            return `
                <div class="provider-pill" title="${esc(provider.last_error || '')}">
                    <span>${esc(provider.name)} cooling down${retry ? `, retry in ${retry}` : ""}</span>
                    ${detail}
                </div>
            `;
        }).join("");
    }

    function formatRetryAfter(totalSeconds) {
        if (!totalSeconds) return "";
        if (totalSeconds < 60) return `${totalSeconds}s`;
        const minutes = Math.ceil(totalSeconds / 60);
        return `${minutes}m`;
    }

    function renderQueue() {
        const list = $("#queue-list");
        if (!queueData.length) {
            list.innerHTML = '<p class="empty-queue">No downloads yet</p>';
            return;
        }
        const stoppable = ["queued", "resolving", "downloading", "converting", "resampling", "embedding"];
        list.innerHTML = queueData.map((t) => `
            <div class="queue-item status-${esc(t.status)}">
                <img class="queue-cover" src="${esc(t.cover_url || '')}" alt=""
                     onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 width=%2240%22 height=%2240%22><rect fill=%22%23262626%22 width=%2240%22 height=%2240%22/></svg>'">
                <div class="queue-info">
                    <div class="queue-title">${esc(t.title || t.url || t.isrc)}</div>
                    <div class="queue-status">${esc(statusText(t))}</div>
                    ${t.status === "downloading" ? `<div class="queue-progress"><div class="queue-progress-bar" style="width:${jsNum(t.progress)}%"></div></div>` : ""}
                    ${t.status === "completed" && t.output_path ? `<div class="queue-path">${esc(t.output_path)}</div>` : ""}
                </div>
                ${["failed", "cancelled"].includes(t.status) ? `<button class="btn-stop-task btn-retry-task" title="Try again" onclick="window._sfRetryTask('${escJs(t.id)}')">&#x21BB;</button>` : ""}
                ${stoppable.includes(t.status) || t.retry_at ? `<button class="btn-stop-task" title="Stop download" onclick="window._sfCancelTask('${escJs(t.id)}')">&#x25A0;</button>` : ""}
            </div>
        `).join("");
    }

    function statusText(t) {
        switch (t.status) {
            case "queued": return "Queued";
            case "resolving": return "Resolving...";
            case "downloading": return t.error ? `⚠ ${t.error}` : `Downloading ${Math.round(t.progress)}%`;
            case "converting": return "Converting...";
            case "resampling": return "Resampling to Hi-Res...";
            case "embedding": return "Embedding metadata & lyrics...";
            case "completed": return `✓ Completed${t.source ? ' via ' + t.source : ''}`;
            case "failed": return `✕ Failed: ${t.error}`
                + (t.retry_at ? ` (next try at ${new Date(t.retry_at * 1000).toLocaleTimeString()})` : "");
            case "cancelled": return "✕ Cancelled";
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
            toast(`"${data.title || data.url}" downloaded`, "success");
            // Refresh history if on history page
            if ($("#page-history").classList.contains("active")) loadHistory();
        }
        // The app tries again by itself, so only the last failure is worth a message.
        if (data.status === "failed" && !data.retry_at) toast(`"${data.title || data.url}" failed: ${data.error}`, "error");
        if (data.status === "cancelled") toast(`"${data.title || data.url}" cancelled`, "info");
    });

    // ── Search Filters Modal ───────────────────────────────
    $("#btn-search-filters").addEventListener("click", () => {
        _syncSearchFilterModalFromState();
        searchFilterModal.classList.remove("hidden");
    });
    $("#btn-close-search-filters").addEventListener("click", () => searchFilterModal.classList.add("hidden"));
    searchFilterModal.querySelector(".modal-overlay").addEventListener("click", () => searchFilterModal.classList.add("hidden"));
    $("#btn-reset-search-filters").addEventListener("click", () => {
        _searchFilters = JSON.parse(JSON.stringify(_defaultSearchFilters));
        _syncSearchFilterModalFromState();
        _renderSearchFilterSummary();
    });
    $("#btn-apply-search-filters").addEventListener("click", () => {
        _applySearchFilterModalToState();
        searchFilterModal.classList.add("hidden");
        if (_latestSearchPayload) _rerenderSearchFromState();
    });

    // ── Settings Modal ──────────────────────────────────────
    $("#btn-settings").addEventListener("click", async () => {
        try {
            const resp = await fetch("/api/settings");
            const s = await resp.json();
            $("#setting-dir").value = s.output_dir || "";
            $("#setting-source").value = s.preferred_source || "tidal";
            $("#setting-quality").value = s.quality || "LOSSLESS";
            $("#setting-lyrics").checked = s.embed_lyrics !== false;
            $("#setting-resample").checked = s.auto_resample !== false;
        } catch (e) { /* ignore */ }
        settingsModal.classList.remove("hidden");
    });
    $("#btn-close-settings").addEventListener("click", () => settingsModal.classList.add("hidden"));
    settingsModal.querySelector(".modal-overlay").addEventListener("click", () => settingsModal.classList.add("hidden"));

    // ── Update Check ──────────────────────────────────────────
    $("#btn-check-update").addEventListener("click", async () => {
        try {
            const resp = await fetch("/api/check-update");
            const data = await resp.json();
            if (data.update_available) {
                const width = 68;
                const lines = [
                    "",
                    ` ╭${"─".repeat(width - 2)}╮`,
                    ` │  NEW VERSION AVAILABLE! (${data.current} -> ${data.latest})${" ".repeat(Math.max(0, width - 2 - 32 - data.current.length - data.latest.length))}│`,
                    ` ├${"─".repeat(width - 2)}┤`,
                    ` │  Module: pip install -U songsfetch${" ".repeat(Math.max(0, width - 2 - 30))}│`,
                    ` │  App:    https://github.com/ShuShuzinhuu/SpotiFLAC-Module-Version${" ".repeat(Math.max(0, width - 2 - 56))}│`,
                    ` ╰${"─".repeat(width - 2)}╯`,
                    ""
                ];
                alert(lines.join("\n"));
            } else {
                alert("You are on the latest version!");
            }
        } catch (e) {
            alert("Could not check for updates.");
        }
    });

    $("#btn-save-settings").addEventListener("click", async () => {
        try {
            await fetch("/api/settings", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    output_dir: $("#setting-dir").value,
                    preferred_source: $("#setting-source").value,
                    quality: $("#setting-quality").value,
                    embed_lyrics: $("#setting-lyrics").checked,
                    auto_resample: $("#setting-resample").checked,
                }),
            });
            toast("Settings saved", "success");
            settingsModal.classList.add("hidden");
        } catch (e) {
            toast(e.message, "error");
        }
    });

    $("#btn-sync-proxies").addEventListener("click", async () => {
        const btn = $("#btn-sync-proxies");
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = "Syncing...";
        try {
            const resp = await fetch("/api/proxies/refresh", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
            });
            const data = await resp.json();
            if (!resp.ok || data.error) {
                throw new Error(data.error || "Failed to trigger proxy sync");
            }
            toast(`Proxy registry updated from ${data.registry_repo}`, "success");
        } catch (e) {
            toast(e.message || "Failed to trigger proxy sync", "error");
        } finally {
            btn.disabled = false;
            btn.textContent = originalText;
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
    function showLoading() {
        hideAll();
        if (searchFilters) searchFilters.classList.remove("hidden");
        loading.classList.remove("hidden");
    }

    function showEmpty() {
        hideAll();
        if (searchFilters) searchFilters.classList.add("hidden");
        empty.classList.remove("hidden");
    }
    function hideAll() {
        $("#search-results").classList.add("hidden");
        $("#resolve-results").classList.add("hidden");
        loading.classList.add("hidden");
        empty.classList.add("hidden");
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
        el.textContent = msg;
        $("#toast-container").appendChild(el);
        setTimeout(() => el.remove(), 4000);
    }

    // ── Preview Player ────────────────────────────────────────
    const PREVIEW_PLAY_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>';
    const PREVIEW_PAUSE_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>';
    const PREVIEW_SPINNER_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="20" stroke-dashoffset="10"><animateTransform attributeName="transform" type="rotate" from="0 12 12" to="360 12 12" dur="1s" repeatCount="indefinite"/></circle></svg>';

    let _preview = null;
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
            if (end()) toast("Preview unavailable — try again later", "error");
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

    function previewBtn(previewUrl) {
        if (!previewUrl) return "";
        return `<button class="btn-preview" onclick="window.sfTogglePreview('${escJs(previewUrl)}', this)" title="Preview"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>`;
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

    function _ensureSearchSentinel() {
        if (!searchPagination.hasMore || searchPagination.loading) return;
        if (!_isSectionEnabled("tracks")) return;
        const section = $("#tracks-results-section");
        if (!section) return;

        _unwatchSentinel("search-tracks-sentinel");
        const existing = $("#search-tracks-sentinel");
        if (existing) existing.remove();

        const sentinel = document.createElement("div");
        sentinel.id = "search-tracks-sentinel";
        sentinel.className = "load-sentinel";
        sentinel.textContent = "Scroll to load more tracks";
        section.appendChild(sentinel);
        _watchSentinel("search-tracks-sentinel", loadMoreSearch);
    }

    let _searchScrollTicking = false;
    window.addEventListener("scroll", () => {
        if (_searchScrollTicking) return;
        _searchScrollTicking = true;
        requestAnimationFrame(() => {
            _searchScrollTicking = false;
            if (!searchPagination.hasMore || searchPagination.loading) return;
            const sentinel = $("#search-tracks-sentinel");
            if (!sentinel) return;
            const rect = sentinel.getBoundingClientRect();
            if (rect.top <= (window.innerHeight + 300)) {
                loadMoreSearch();
            }
        });
    }, { passive: true });

    // Init
    _renderSearchFilterSummary();
    updateQueueBadge();
    // Load history on init if history page is active
    if ($("#page-history").classList.contains("active")) loadHistory();
})();
