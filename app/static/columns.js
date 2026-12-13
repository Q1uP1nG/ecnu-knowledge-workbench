export const coreLabels = { all: "全部", filled: "已填", pending: "待提取", no_abstract: "无摘要" };

const fields = {
  services: ["分类", "标签"],
  policies: ["发布部门", "申报截止时间", "申报状态"],
  companies: ["所属行业", "主营产品/技术方向"],
  faculty: ["主归属院系", "职称"],
  papers: ["第一作者", "发表年份", "核心问题"],
  patents: ["申请号", "公开/公告号", "授权年份"],
  projects: ["负责人", "项目时间"],
};

export function recordColumns(kind, record, unitName) {
  const values = record.values;
  return fields[kind].map(label => {
    let value = values[label];
    if (label === "主归属院系") value = unitName(record.org_unit_id) || values["所属学院/系"];
    if (label === "核心问题") {
      value = coreLabels[String(values["解决的核心问题"] ?? "").trim() ? "filled" :
        String(values["技术摘要"] ?? "").trim() ? "pending" : "no_abstract"];
    }
    return { label, value: value ?? "" };
  });
}

export const columnLabels = kind => fields[kind];

export function readOnlyValue(label, value) {
  if (typeof value !== "string") return { text: value, href: "" };
  const candidate = value.trim();
  if (/^https?:\/\/\S+$/i.test(candidate)) {
    try { return { text: value, href: new URL(candidate).href }; }
    catch { /* Unparseable values remain plain text. */ }
  }
  const text = label.includes("关键词") ? value.split(/[;；]/).map(keyword => keyword.trim()).filter(Boolean).join(" · ") : value;
  return { text, href: "" };
}
