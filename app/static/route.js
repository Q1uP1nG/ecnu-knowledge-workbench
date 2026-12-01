import { coreLabels } from "./columns.js";

const research = ["faculty", "papers", "patents", "projects"];
const kinds = ["services", "policies", "companies", ...research];
export const pageSizes = [20, 50, 100];
const positive = value => /^\d+$/.test(value || "") && Number(value) > 0 && Number.isSafeInteger(Number(value));

export function readRoute(hash) {
  const [page, raw] = hash.replace(/^#/, "").split("?");
  const q = new URLSearchParams(raw);
  if (page === "library") {
    const kind = kinds.includes(q.get("kind")) ? q.get("kind") : "services";
    const size = Number(q.get("size"));
    return { page, kind, library: research.includes(kind) ? "research" : kind, query: q.get("q") || "",
      review: ["pending", "approved", "ignored"].includes(q.get("review")) ? q.get("review") : "",
      unitScope: q.get("unit_scope") === "academic" ? "academic" : "all",
      profileState: ["complete", "bare", "bare_with_outputs", "bare_no_outputs"].includes(q.get("profile_state"))
        ? q.get("profile_state") : "all",
      coreState: Object.hasOwn(coreLabels, q.get("core_problem_state")) ? q.get("core_problem_state") : "all",
      pageSize: pageSizes.includes(size) ? size : 20,
      number: positive(q.get("page")) ? Math.min(Number(q.get("page")), 1000000000) : 1 };
  }
  if (page === "sources") return { page, tab: q.get("tab") === "runs" ? "runs" : "plan",
    run: positive(q.get("run")) ? Number(q.get("run")) : null };
  if (page === "export") return { page, tab: q.get("tab") === "export" ? "export" : "import" };
  return { page: page === "units" ? "units" : "dashboard" };
}

export function writeRoute(page, params = {}) {
  const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value !== "" && value != null));
  return "#" + page + (query.size ? "?" + query : "");
}
