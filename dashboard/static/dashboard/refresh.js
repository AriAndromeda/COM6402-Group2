(() => {
    const dashboard = document.getElementById("main-content");
    const status = document.getElementById("dashboard-refresh-status");
    const refreshButton = document.getElementById("dashboard-refresh");
    const pauseButton = document.getElementById("dashboard-pause");
    const regionIds = [
        "dashboard-ai-status", "dashboard-metrics", "dashboard-demand", "dashboard-waiting-times",
        "dashboard-requests", "dashboard-centres", "dashboard-updated",
    ];
    const delay = Number(dashboard.dataset.refreshSeconds) * 1000;
    const requestTimeout = 10_000;
    let timer;
    let inFlight = false;
    let paused = false;
    let accessLost = false;

    function showStatus(message) {
        if (status.textContent !== message) {
            status.textContent = message;
        }
    }

    function schedule() {
        clearTimeout(timer);
        if (!paused && !inFlight && !accessLost && !document.hidden) {
            timer = setTimeout(refresh, delay);
        }
    }

    async function refresh() {
        if (inFlight || accessLost || document.hidden) {
            return;
        }
        const regions = regionIds.map(id => document.getElementById(id));
        const hasFocus = () => regions.some(region => region.contains(document.activeElement));
        if (hasFocus()) {
            schedule();
            return;
        }

        clearTimeout(timer);
        inFlight = true;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), requestTimeout);
        try {
            // The address bar contains the applied filters. The form stays in place.
            const response = await fetch(window.location.href, {
                method: "GET",
                cache: "no-store",
                signal: controller.signal,
            });
            if (response.redirected || response.status === 401 || response.status === 403) {
                accessLost = true;
                pauseButton.disabled = true;
                showStatus("Dashboard access ended. Select Refresh now to reconnect.");
                return;
            }
            if (!response.ok) {
                throw new Error("Dashboard request failed");
            }
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            const replacements = regionIds.map(id => page.getElementById(id));
            if (page.getElementById(dashboard.id)?.dataset.refreshReady !== "true" || replacements.includes(null)) {
                throw new Error("Dashboard data unavailable");
            }
            if (!hasFocus()) {
                regions.forEach((region, index) => {
                    if (!region.isEqualNode(replacements[index])) {
                        region.replaceWith(replacements[index]);
                    }
                });
                showStatus("");
            }
        } catch {
            showStatus(controller.signal.aborted
                ? "Dashboard refresh timed out. The displayed data may be out of date."
                : "Dashboard data could not be refreshed. The displayed data may be out of date.");
        } finally {
            clearTimeout(timeout);
            inFlight = false;
            schedule();
        }
    }

    refreshButton.addEventListener("click", () => {
        if (accessLost) {
            window.location.reload();
        } else {
            refresh();
        }
    });
    pauseButton.addEventListener("click", () => {
        paused = !paused;
        pauseButton.textContent = paused ? "Resume auto-refresh" : "Pause auto-refresh";
        schedule();
    });
    document.addEventListener("visibilitychange", schedule);
    refreshButton.hidden = false;
    pauseButton.hidden = false;
    schedule();
})();
