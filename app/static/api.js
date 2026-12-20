export async function jsonResponse(response, fallback = "请求失败") {
  if (response.status === 204) return null;
  const result = await response.json().catch(() => {
    throw new Error(`${response.ok ? "服务器返回了无效响应" : fallback} · HTTP ${response.status}`);
  });
  if (!response.ok) {
    const detail = result?.detail;
    throw new Error(Array.isArray(detail) ? detail.map(item => item.msg).join("；") : detail || `${fallback} · HTTP ${response.status}`);
  }
  return result;
}

export async function api(endpoint, method = "GET", body) {
  const init = { method };
  if (body !== undefined) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(body);
  }
  return jsonResponse(await fetch("/api/" + endpoint, init));
}

export async function downloadFile(endpoint, params) {
  const query = new URLSearchParams(params);
  const native = endpoint === "export/bundle" || endpoint.startsWith("export/jsonl/");
  if (native) query.set("prepare", "true");
  const init = native ? { method: "POST" } : {};
  if (endpoint === "export/bundle") init.signal = AbortSignal.timeout(180_000);
  const response = await fetch("/api/" + endpoint + (query.size ? "?" + query : ""), init);
  if (!response.ok) await jsonResponse(response, "下载失败");
  if (native) {
    const { url, filename, truncated } = await jsonResponse(response, "生成下载文件失败");
    if (!/^\/api\/export\/download\/[a-f0-9]{32}$/.test(url)) throw new Error("服务器返回了无效的下载地址");
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.click();
    return truncated;
  }
  const blob = await response.blob(), link = document.createElement("a");
  const encodedName = response.headers.get("content-disposition")?.split("UTF-8''")[1];
  link.download = encodedName ? decodeURIComponent(encodedName) : "export";
  link.href = URL.createObjectURL(blob);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  return Number(response.headers.get("X-Truncated-Records") || 0);
}
