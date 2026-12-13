import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import test from "node:test";

const browserPath = process.env.KB_TEST_BROWSER;
const run = { id: 7, source_id: "fixture", status: "succeeded", mode: "incremental", started_at: "2026-12-03T00:00:00Z",
  inserted: 1, updated: 0, skipped: 0, failed: 0 };
const downloadName = "workbench-native-fixture.zip";
const downloadRoute = "/api/export/download/" + "a".repeat(32);
const downloadContent = "workbench download fixture";

async function waitFor(check, label) {
  for (let i = 0; i < 100; i++) {
    if (await check()) return;
    await delay(100);
  }
  assert.fail(label);
}

function fixture() {
  let downloadable = false;
  return createServer(async (request, response) => {
    const url = new URL(request.url, "http://127.0.0.1");
    const route = url.pathname;
    if (route === downloadRoute) {
      if (!downloadable) return response.writeHead(404).end();
      downloadable = false;
      response.writeHead(200, { "Content-Type": "application/zip", "Content-Length": Buffer.byteLength(downloadContent),
        "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(downloadName)}` });
      response.write(downloadContent.slice(0, 9));
      await delay(250);
      response.end(downloadContent.slice(9));
      return;
    }
    if (route.startsWith("/api/")) {
      let payload;
      if (route === "/api/export/bundle" && url.searchParams.get("prepare") === "true") {
        if (request.method !== "POST") return response.writeHead(405).end();
        downloadable = true;
        payload = { url: downloadRoute, filename: downloadName, truncated: 3 };
      }
      if (route === "/api/schema" || route === "/api/research-refresh") payload = {};
      if (route === "/api/sources") {
        payload = [{ id: "fixture", label: "Fixture source", enabled: false, cron: "0 4 * * *", options: {} }];
      }
      if (route === "/api/runs") payload = [run, { ...run, id: 6 }];
      const logRoute = /^\/api\/runs\/(\d+)\/logs$/.exec(route);
      if (logRoute) {
        const before = url.searchParams.has("before");
        const level = url.searchParams.get("level") || "info";
        const logs = url.searchParams.has("after") ? [] : Array.from({ length: 120 }, (_, index) => {
          const id = (before ? 1 : 121) + index;
          return { id, created_at: run.started_at, level, message: "fixture " + id };
        });
        payload = { run: { ...run, id: Number(logRoute[1]) }, logs, has_older: !before };
      }
      if (payload === undefined) return response.writeHead(404).end();
      response.writeHead(200, { "Content-Type": "application/json; charset=utf-8" }).end(JSON.stringify(payload));
      return;
    }
    const path = route === "/" ? "/static/index.html" : route;
    if (!/^\/static\/[\w/.-]+\.(?:html|css|js)$/.test(path) || path.includes("..")) {
      response.writeHead(404).end();
      return;
    }
    try {
      const body = await readFile(new URL("../app" + path, import.meta.url));
      const type = { html: "text/html", css: "text/css", js: "text/javascript" }[path.split(".").at(-1)];
      response.writeHead(200, { "Content-Type": type + "; charset=utf-8" }).end(body);
    } catch {
      response.writeHead(404).end();
    }
  });
}

test("real Vue supports accessible logs and starts a browser-managed export", {
  skip: !browserPath && "Set KB_TEST_BROWSER to a Chromium headless executable",
  timeout: 45000,
}, async () => {
  const server = fixture();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const profile = await mkdtemp(join(tmpdir(), "workbench-browser-"));
  const args = ["--headless", "--disable-gpu", "--disable-background-networking", "--no-first-run",
    "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank"];
  if (process.env.KB_TEST_BROWSER_NO_SANDBOX === "1") args.unshift("--no-sandbox");
  const browser = spawn(browserPath, args, { windowsHide: true, stdio: "ignore" });
  let socket, port, launchError;
  browser.on("error", error => { launchError = error; });
  try {
    await waitFor(async () => {
      if (launchError) throw launchError;
      const file = await readFile(join(profile, "DevToolsActivePort"), "utf8").catch(() => "");
      port = Number(file.trim().split(/\r?\n/)[0]);
      return port;
    }, "Chromium did not open its DevTools port");
    const pages = await (await fetch("http://127.0.0.1:" + port + "/json/list")).json();
    socket = new WebSocket(pages.find(page => page.type === "page").webSocketDebuggerUrl);
    await once(socket, "open");
    let serial = 0;
    const pending = new Map();
    socket.addEventListener("message", event => {
      const result = JSON.parse(event.data);
      const item = pending.get(result.id);
      if (!item) return;
      pending.delete(result.id);
      if (result.error) item.reject(new Error(result.error.message));
      else item.resolve(result.result);
    });
    const send = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++serial;
      pending.set(id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });
    const evaluate = async expression => (await send("Runtime.evaluate", { expression, returnByValue: true })).result.value;
    async function enter(selector) {
      await evaluate(`document.querySelector(${JSON.stringify(selector)}).focus()`);
      const key = { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 };
      await send("Input.dispatchKeyEvent", { ...key, type: "keyDown", text: "\r", unmodifiedText: "\r" });
      await send("Input.dispatchKeyEvent", { ...key, type: "keyUp" });
    }
    async function pageLogs(first) {
      await waitFor(() => evaluate(`document.querySelector(".logs > div:first-child span")?.textContent.trim() === "fixture ${first}"`),
        "Expected logs starting at " + first);
    }
    const pressPager = () => waitFor(() => evaluate(`(() => {
      const button = document.querySelector(".log-toolbar .page-tools button");
      if (!button || button.disabled) return false;
      button.click();
      return true;
    })()`), "Log pagination control was not available");

    for (const [width, height] of [[1366, 600], [390, 740]]) {
      await send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false });
      await send("Page.navigate", { url: `http://127.0.0.1:${server.address().port}/#sources?tab=runs` });
      await pageLogs(121);
      assert(await evaluate(`(() => {
        const log = document.querySelector(".logs");
        return log.clientWidth > 0 && log.clientHeight > 0 && log.scrollHeight > log.clientHeight;
      })()`));
      await enter(".run-list button:nth-child(2)");
      await waitFor(() => evaluate('document.querySelector(".log-panel .run-id")?.textContent.trim() === "#6"'),
        "Enter did not select a run");
      await pressPager();
      await pageLogs(1);
      await pressPager();
      await pageLogs(121);
      await evaluate(`(() => {
        const filter = document.querySelector(".log-toolbar select");
        filter.value = "error";
        filter.dispatchEvent(new Event("change"));
      })()`);
      await waitFor(() => evaluate('document.querySelectorAll(".logs b.error").length === 120'), "Error filter was not applied");
      await enter(".top-tabs button:first-child");
      await waitFor(() => evaluate('!document.querySelector(".log-panel") && !!document.querySelector(".plan-panel")'),
        "Enter did not leave the log view");
    }
    await send("Page.setDownloadBehavior", { behavior: "allow", downloadPath: profile });
    await send("Page.navigate", { url: `http://127.0.0.1:${server.address().port}/#export?tab=export` });
    await waitFor(() => evaluate('!!document.querySelector(".export-submit")'), "Export controls were not available");
    await evaluate('document.querySelector(\'input[name="export-format"][value="bundle"]\').click()');
    await enter(".export-submit");
    await waitFor(() => evaluate('document.querySelector(".notice")?.textContent.includes("完整 JSONL")'),
      "The prepared download did not report truncation");
    await waitFor(async () => (await readFile(join(profile, downloadName), "utf8").catch(() => "")) === downloadContent,
      "Chromium did not save the prepared ZIP transfer");
  } finally {
    socket?.close();
    browser.kill();
    server.closeAllConnections();
    server.close();
  }
});
