const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../dashboard/static/dashboard/refresh.js"), "utf8");
const template = fs.readFileSync(path.join(__dirname, "../templates/dashboard/index.html"), "utf8");
const pauseButtonMarkup = template.match(/<button\b([^>]*\bid="dashboard-pause"[^>]*)>([^<]*)<\/button>/);
const regionIds = [
    "dashboard-metrics", "dashboard-demand", "dashboard-waiting-times",
    "dashboard-requests", "dashboard-centres", "dashboard-updated",
];

function dashboardPage() {
    const nodes = new Map();
    const timers = new Map();
    const requests = [];
    const appliedUrl = "https://heatshield.test/?status=new&priority=high&area=Bolton&q=cooling";
    let timerId = 0;
    let reloads = 0;

    function element(id, options = {}) {
        return {
            id, textContent: "", dataset: {}, events: {}, attributes: {},
            addEventListener(name, listener) { this.events[name] = listener; },
            setAttribute(name, value) { this.attributes[name] = value; },
            contains(node) { return node === this; },
            isEqualNode(other) { return this.id === other.id && this.textContent === other.textContent; },
            replaceWith(replacement) { nodes.set(id, replacement); },
            ...options,
        };
    }

    for (const id of [...regionIds, "dashboard-refresh-status", "dashboard-refresh", "dashboard-pause"]) {
        nodes.set(id, element(id, { textContent: regionIds.includes(id) ? "Previous data" : "" }));
    }
    nodes.get("dashboard-pause").textContent = pauseButtonMarkup[2];
    nodes.set("main-content", element("main-content", { dataset: { refreshSeconds: "45" } }));
    const form = element("filters", { query: "draft edit", status: "new", priority: "high", area: "Bolton" });
    nodes.set(form.id, form);

    vm.runInNewContext(script, {
        AbortController,
        document: { getElementById: id => nodes.get(id) ?? null, activeElement: form, addEventListener() {} },
        window: { location: { href: appliedUrl, reload() { reloads++; } } },
        setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; },
        clearTimeout(id) { timers.delete(id); },
        fetch(url, options) {
            return new Promise((resolve, reject) => {
                options.signal.addEventListener("abort", () => reject(options.signal.reason), { once: true });
                requests.push({ url, options, resolve });
            });
        },
        DOMParser: class {
            parseFromString(body) {
                const page = new Map(regionIds.map(id => [id, element(id, { textContent: "Updated data" })]));
                page.set("main-content", element("main-content", { dataset: { refreshReady: body } }));
                page.set(form.id, element(form.id, { query: "server-rendered filter" }));
                return { getElementById: id => page.get(id) ?? null };
            }
        },
    });

    return {
        nodes, requests, appliedUrl, form,
        reloadCount: () => reloads,
        delays: () => [...timers.values()].map(timer => timer.delay),
        click: id => nodes.get(id).events.click(),
        runTimer(delay) {
            const entry = [...timers].find(([, timer]) => timer.delay === delay);
            assert.ok(entry, `Expected a timer scheduled for ${delay} ms`);
            const [id, timer] = entry;
            timers.delete(id);
            return timer.callback();
        },
    };
}

const refreshDelay = 45_000;
const requestDeadline = 10_000;
const successfulResponse = { ok: true, status: 200, text: async () => "true" };

test("schedules the configured delay and prevents overlapping refreshes", async () => {
    const page = dashboardPage();
    assert.deepEqual(page.delays(), [refreshDelay]);
    assert.equal(page.requests.length, 0);

    const refresh = page.runTimer(refreshDelay);
    page.click("dashboard-refresh");
    assert.equal(page.requests.length, 1);
    assert.deepEqual(page.delays(), [requestDeadline]);
    assert.equal(page.requests[0].options.method, "GET");

    page.requests[0].resolve(successfulResponse);
    await refresh;
    assert.deepEqual(page.delays(), [refreshDelay]);
});

test("retains existing data on a failed or incomplete response and recovers on retry", async () => {
    const page = dashboardPage();
    const original = regionIds.map(id => page.nodes.get(id));
    for (const response of [{ ok: false, status: 503 }, { ...successfulResponse, text: async () => "false" }]) {
        const refresh = page.runTimer(refreshDelay);
        page.requests.at(-1).resolve(response);
        await refresh;
        regionIds.forEach((id, index) => assert.equal(page.nodes.get(id), original[index]));
        assert.match(page.nodes.get("dashboard-refresh-status").textContent, /out of date/);
    }

    const retry = page.runTimer(refreshDelay);
    page.requests.at(-1).resolve(successfulResponse);
    await retry;
    regionIds.forEach(id => assert.equal(page.nodes.get(id).textContent, "Updated data"));
    assert.equal(page.nodes.get("dashboard-refresh-status").textContent, "");
});

test("aborts a stalled refresh, keeps stale data visible and recovers on retry", async () => {
    const page = dashboardPage();
    const refresh = page.runTimer(refreshDelay);
    const stalled = page.requests[0];

    page.runTimer(requestDeadline);
    await refresh;
    assert.equal(stalled.options.signal.aborted, true);
    assert.equal(page.nodes.get("dashboard-metrics").textContent, "Previous data");
    assert.match(page.nodes.get("dashboard-refresh-status").textContent, /timed out/);
    assert.deepEqual(page.delays(), [refreshDelay]);

    const retry = page.runTimer(refreshDelay);
    assert.equal(page.requests[1].options.signal.aborted, false);
    page.requests[1].resolve(successfulResponse);
    await retry;
    assert.equal(page.nodes.get("dashboard-metrics").textContent, "Updated data");
    assert.equal(page.nodes.get("dashboard-refresh-status").textContent, "");
});

test("pauses and resumes automatic refresh", async () => {
    const page = dashboardPage();
    const pauseButton = page.nodes.get("dashboard-pause");
    assert.doesNotMatch(pauseButtonMarkup[1], /\baria-pressed\b/);
    assert.equal(pauseButton.textContent, "Pause auto-refresh");
    assert.deepEqual(page.delays(), [refreshDelay]);

    page.click("dashboard-pause");
    assert.equal(pauseButton.textContent, "Resume auto-refresh");
    assert.equal(pauseButton.attributes["aria-pressed"], undefined);
    assert.deepEqual(page.delays(), []);
    assert.equal(page.requests.length, 0);

    page.click("dashboard-pause");
    assert.equal(pauseButton.textContent, "Pause auto-refresh");
    assert.equal(pauseButton.attributes["aria-pressed"], undefined);
    const refresh = page.runTimer(refreshDelay);
    assert.equal(page.requests.length, 1);
    page.requests[0].resolve(successfulResponse);
    await refresh;
    assert.deepEqual(page.delays(), [refreshDelay]);
});

for (const [name, response] of [
    ["sign-in redirect", { ok: true, status: 200, redirected: true }],
    ["401", { ok: false, status: 401 }],
    ["403", { ok: false, status: 403 }],
]) {
    test(`stops automatic refresh after ${name}`, async () => {
        const page = dashboardPage();
        const refresh = page.runTimer(refreshDelay);
        page.requests[0].resolve(response);
        await refresh;

        assert.deepEqual(page.delays(), []);
        assert.equal(page.nodes.get("dashboard-pause").disabled, true);
        assert.match(page.nodes.get("dashboard-refresh-status").textContent, /access ended/);
        page.click("dashboard-refresh");
        assert.equal(page.reloadCount(), 1);
        assert.equal(page.requests.length, 1);
    });
}

test("uses the applied filters and preserves unsaved form input", async () => {
    const page = dashboardPage();
    const refresh = page.runTimer(refreshDelay);
    assert.equal(page.requests[0].url, page.appliedUrl);
    page.requests[0].resolve(successfulResponse);
    await refresh;

    assert.equal(page.nodes.get("filters"), page.form);
    assert.equal(page.form.query, "draft edit");
    assert.equal(page.form.status, "new");
    assert.equal(page.form.priority, "high");
    assert.equal(page.form.area, "Bolton");
    assert.equal(page.nodes.get("dashboard-requests").textContent, "Updated data");
});
