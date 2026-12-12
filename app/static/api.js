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
  const response = await fetch("/api/" + endpoint + (query.size ? "?" + query : ""));
  if (!response.ok) await jsonResponse(response, "下载失败");
  const blob = await response.blob(), link = document.createElement("a");
  const encodedName = response.headers.get("content-disposition")?.split("UTF-8''")[1];
  link.download = encodedName ? decodeURIComponent(encodedName) : "export";
  link.href = URL.createObjectURL(blob);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  return Number(response.headers.get("X-Truncated-Records") || 0);
}

export async function downloadBundle(params) {
  const query = new URLSearchParams(params);
  let response;
  try {
    response = await fetch("/api/export/bundle/prepare?" + query, { method: "POST" });
  } catch (error) {
    throw new Error("无法连接工作台的导出服务，请确认工作台仍在运行后重试。", { cause: error });
  }
  const prepared = await jsonResponse(response, "ZIP 生成失败");
  const link = document.createElement("a");
  link.href = prepared.download_url;
  link.download = "";
  link.click();
  return prepared.truncated;
}
