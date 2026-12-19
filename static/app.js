// Rwanda Healthcare Locator - frontend.
//
// Finds hospitals, clinics and pharmacies through the Flask API, which talks
// to Geoapify, and shows Rwanda's national health indicators from the World
// Bank. No framework: plain DOM code, so the page stays small and fast on
// mobile data.

document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("search-form");
    const cityInput = document.getElementById("city-input");
    const locateBtn = document.getElementById("locate-btn");
    const typeInputs = document.querySelectorAll('input[name="type"]');
    const quickAreas = document.querySelectorAll(".chip[data-city]");
    const filterInput = document.getElementById("filter-input");
    const sortSelect = document.getElementById("sort-select");
    const grid = document.getElementById("facilities-grid");
    const statusBar = document.getElementById("status-bar");
    const errorBox = document.getElementById("error-box");
    const serverNameEl = document.getElementById("server-name");
    const statsGrid = document.getElementById("health-stats-grid");
    const skeletonTemplate = document.getElementById("skeleton-card");

    let facilities = [];
    let locationLabel = "";
    let inFlight = null;   // AbortController for the search currently running
    let lastSearch = null; // repeated when the facility type changes

    // ---------- helpers ----------

    function escapeHTML(text) {
        const div = document.createElement("div");
        div.textContent = text ?? "";
        return div.innerHTML;
    }

    // Only allow http(s) links from external data, never javascript: or data:.
    function safeUrl(value) {
        try {
            const url = new URL(value);
            return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
        } catch {
            return null;
        }
    }

    // Keep the digits and a leading + so tel: links always dial correctly.
    function telHref(phone) {
        const first = String(phone).split(/[;,/]/)[0];
        const cleaned = first.replace(/[^\d+]/g, "");
        return cleaned.length >= 3 ? `tel:${cleaned}` : null;
    }

    function formatDistance(km) {
        if (km < 1) return `${Math.round(km * 1000)} m`;
        return `${km.toFixed(1)} km`;
    }

    function selectedType() {
        return document.querySelector('input[name="type"]:checked').value;
    }

    function setType(value) {
        typeInputs.forEach(input => { input.checked = input.value === value; });
    }

    function plural(n, word) {
        return `${n} ${word}${n === 1 ? "" : "s"}`;
    }

    // ---------- status and errors ----------

    function showError(message) {
        errorBox.textContent = message;
        errorBox.hidden = false;
        grid.innerHTML = "";
        statusBar.textContent = "";
        grid.setAttribute("aria-busy", "false");
    }

    function hideError() {
        errorBox.hidden = true;
        errorBox.textContent = "";
    }

    function showSkeletons(count = 6) {
        grid.innerHTML = "";
        for (let i = 0; i < count; i++) {
            grid.appendChild(skeletonTemplate.content.cloneNode(true));
        }
        grid.setAttribute("aria-busy", "true");
    }

    // ---------- national statistics ----------

    async function loadHealthStats() {
        try {
            const res = await fetch("/api/health-stats");
            const data = await res.json();
            if (!res.ok || !Array.isArray(data.stats) || data.stats.length === 0) throw new Error();

            statsGrid.innerHTML = data.stats.map(stat => {
                const unit = stat.unit === "%" ? "%" : "";
                const unitWords = stat.unit === "%" ? "" : `<span class="stat-unit">${escapeHTML(stat.unit)}</span>`;
                return `
                    <div class="stat-card">
                        <div class="stat-value">${escapeHTML(String(stat.value))}${unit} ${unitWords}</div>
                        <div class="stat-label">${escapeHTML(stat.indicator)}</div>
                        <div class="stat-year">${escapeHTML(stat.year)}</div>
                    </div>`;
            }).join("");
        } catch {
            statsGrid.innerHTML = `<p class="notice">National health statistics could not be loaded right now.</p>`;
        }
    }

    // ---------- results ----------

    function summary(items) {
        const count = type => items.filter(i => i.type === type).length;
        const parts = [];
        if (count("Hospital")) parts.push(plural(count("Hospital"), "hospital"));
        if (count("Clinic")) parts.push(plural(count("Clinic"), "clinic"));
        if (count("Pharmacy")) parts.push(plural(count("Pharmacy"), "pharmacy").replace("pharmacys", "pharmacies"));
        return parts.join(", ");
    }

    function cardHTML(item) {
        const typeClass = `badge-${item.type.toLowerCase()}`;
        const directions = `https://www.google.com/maps/dir/?api=1&destination=${item.lat},${item.lon}`;
        const tel = item.phone ? telHref(item.phone) : null;
        const website = item.website ? safeUrl(item.website) : null;

        const actions = [
            tel ? `<a class="action action-call" href="${tel}">Call</a>` : "",
            `<a class="action" href="${directions}" target="_blank" rel="noopener">Directions</a>`,
        ].join("");
        // The website sits in the card body, showing its address, so the
        // footer never needs more than two buttons.
        const websiteLine = website
            ? `<p class="facility-website"><a href="${escapeHTML(website)}" target="_blank" rel="noopener">${escapeHTML(new URL(website).hostname.replace(/^www\./, ""))}</a></p>`
            : "";

        return `
            <article class="facility-card">
                <div class="card-top">
                    <h3 class="facility-name">${escapeHTML(item.name)}</h3>
                    <span class="badge ${typeClass}">${escapeHTML(item.type)}</span>
                </div>
                ${item.emergency ? `<p class="tag-emergency">24h emergency</p>` : ""}
                <p class="facility-address">${escapeHTML(item.address)}</p>
                ${item.opening_hours ? `<p class="facility-hours"><span>Hours</span> ${escapeHTML(item.opening_hours)}</p>` : ""}
                ${websiteLine}
                <div class="card-footer">
                    <span class="distance">${formatDistance(item.distance_km)} <span class="muted">away</span></span>
                    <div class="actions">${actions}</div>
                </div>
            </article>`;
    }

    function render() {
        grid.setAttribute("aria-busy", "false");
        const keyword = filterInput.value.trim().toLowerCase();
        const sortBy = sortSelect.value;

        const shown = facilities.filter(item =>
            item.name.toLowerCase().includes(keyword) ||
            item.address.toLowerCase().includes(keyword) ||
            item.district.toLowerCase().includes(keyword)
        );

        shown.sort((a, b) => {
            if (sortBy === "name-asc") return a.name.localeCompare(b.name);
            if (sortBy === "name-desc") return b.name.localeCompare(a.name);
            return a.distance_km - b.distance_km;
        });

        if (facilities.length === 0) {
            statusBar.textContent = `No facilities found near ${locationLabel}.`;
            grid.innerHTML = `<div class="empty-state">
                <p class="empty-title">Nothing found within 12 km</p>
                <p>Try a nearby larger town, or choose "All" facility types.</p>
            </div>`;
            return;
        }

        const filteredNote = shown.length === facilities.length ? "" : ` (${shown.length} match your filter)`;
        statusBar.textContent = `${summary(facilities)} near ${locationLabel}${filteredNote}`;

        if (shown.length === 0) {
            grid.innerHTML = `<div class="empty-state">
                <p class="empty-title">No results match "${escapeHTML(filterInput.value.trim())}"</p>
                <p>Clear the filter to see all ${facilities.length} facilities.</p>
            </div>`;
            return;
        }

        grid.innerHTML = shown.map(cardHTML).join("");
    }

    // ---------- searching ----------

    function updateUrl(params) {
        const url = new URL(window.location.href);
        ["city", "type", "lat", "lon", "category"].forEach(k => url.searchParams.delete(k));
        if (params.city) url.searchParams.set("city", params.city);
        if (params.type && params.type !== "all") url.searchParams.set("type", params.type);
        history.replaceState(null, "", url);
    }

    async function search(params, label) {
        // Cancel the previous search so a slow, older response can never
        // overwrite the results of a newer one.
        if (inFlight) inFlight.abort();
        const controller = new AbortController();
        inFlight = controller;
        lastSearch = { params, label };

        hideError();
        filterInput.value = "";
        statusBar.textContent = `Searching near ${label}...`;
        showSkeletons();

        try {
            const query = new URLSearchParams({ ...params, type: selectedType() });
            const res = await fetch(`/api/facilities?${query}`, { signal: controller.signal });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || "Something went wrong. Please try again.");

            if (data.server && serverNameEl) serverNameEl.textContent = data.server;
            facilities = data.facilities || [];
            locationLabel = data.location || label;
            render();
        } catch (err) {
            if (err.name === "AbortError") return; // replaced by a newer search
            showError(navigator.onLine ? err.message : "You are offline. Reconnect to search for facilities.");
        } finally {
            if (inFlight === controller) inFlight = null;
        }
    }

    function searchByCity(city) {
        const value = (city ?? cityInput.value).trim();
        if (!value) {
            showError("Enter a town or district in Rwanda, or use your location.");
            cityInput.focus();
            return;
        }
        cityInput.value = value;
        updateUrl({ city: value.toLowerCase(), type: selectedType() });
        search({ city: value.toLowerCase() }, value);
    }

    function searchByLocation() {
        if (!("geolocation" in navigator)) {
            showError("Your browser cannot share your location. Search by town instead.");
            return;
        }
        locateBtn.disabled = true;
        statusBar.textContent = "Finding your location...";

        navigator.geolocation.getCurrentPosition(
            position => {
                locateBtn.disabled = false;
                const { latitude, longitude } = position.coords;
                cityInput.value = "";
                updateUrl({ type: selectedType() }); // never put a precise location in the URL
                search({ lat: latitude.toFixed(5), lon: longitude.toFixed(5) }, "your location");
            },
            error => {
                locateBtn.disabled = false;
                const messages = {
                    1: "Location permission was declined. You can still search by town.",
                    2: "Your location could not be found. Search by town instead.",
                    3: "Finding your location took too long. Try again or search by town.",
                };
                showError(messages[error.code] || messages[2]);
            },
            { enableHighAccuracy: false, timeout: 10000, maximumAge: 5 * 60 * 1000 }
        );
    }

    // ---------- events ----------

    form.addEventListener("submit", event => {
        event.preventDefault();
        searchByCity();
    });

    locateBtn.addEventListener("click", searchByLocation);

    quickAreas.forEach(chip => {
        chip.addEventListener("click", () => {
            const label = chip.textContent.trim();
            cityInput.value = label;
            updateUrl({ city: chip.dataset.city, type: selectedType() });
            search({ city: chip.dataset.city }, label);
        });
    });

    // Changing the type repeats the last search (town, popular area or GPS)
    // without asking for the location again.
    typeInputs.forEach(input => input.addEventListener("change", () => {
        if (!lastSearch) return searchByCity();
        const url = new URL(window.location.href);
        if (selectedType() === "all") url.searchParams.delete("type");
        else url.searchParams.set("type", selectedType());
        history.replaceState(null, "", url);
        search(lastSearch.params, lastSearch.label);
    }));

    filterInput.addEventListener("input", render);
    sortSelect.addEventListener("change", render);

    // ---------- first load ----------

    // Restore a shared or bookmarked search, including the app shortcuts
    // (?category=hospital) declared in the web app manifest.
    const startParams = new URLSearchParams(window.location.search);
    const startType = startParams.get("type") || startParams.get("category");
    if (["hospital", "clinic", "pharmacy"].includes(startType)) setType(startType);
    const startCity = startParams.get("city");
    const startChip = startCity && document.querySelector(`.chip[data-city="${CSS.escape(startCity)}"]`);

    loadHealthStats();
    if (startChip) {
        startChip.click();                       // shows the area's proper name
    } else {
        searchByCity(startCity || "Kigali");
    }
});
