import { api } from "./api.js";
import { readRoute, writeRoute } from "./route.js?v=relation-review";
import dashboard from "./modules/dashboard.js?v=workbench-modules";
import units from "./modules/units.js?v=policy-review-zip";
import sources from "./modules/sources.js?v=policy-review-zip";
import library from "./modules/library.js?v=policy-review-zip";
import drawer from "./modules/drawer.js?v=policy-review-zip";
import drawerRelations from "./modules/drawer-relations.js?v=policy-review-zip";
import exchange from "./modules/exchange.js?v=policy-review-zip";

const pages = {
  dashboard: { label: "总览", title: "采集总览", description: "查看知识库规模、院系覆盖与最近采集进度。", icon: "M3 3h7v7H3zm11 0h7v7h-7zM3 14h7v7H3zm11 0h7v7h-7z" },
  units: { label: "院系架构", title: "华东师大院系架构", description: "维护院系层级，查看师资与关联科研成果。", icon: "M12 7v5m-7 5v-5h14v5M9 3h6v4H9zM2 17h6v4H2zm14 0h6v4h-6z" },
  sources: { label: "采集与调度", title: "采集与调度", description: "配置采集范围与定时计划，查看每次任务的运行日志。", icon: "M12 8v4l3 2m6-2a9 9 0 1 1-9-9m5 0h4v4m0-4-5 5" },
  library: { label: "知识库", title: "知识库数据工作台", description: "检索和审核采集记录，补充原始来源没有提供的字段。", icon: "M4 4h6a2 2 0 0 1 2 2v14a4 4 0 0 0-4-2H3V5a1 1 0 0 1 1-1zm16 0h-6a2 2 0 0 0-2 2v14a4 4 0 0 1 4-2h5V5a1 1 0 0 0-1-1z" },
  export: { label: "导入与导出", title: "导入与导出", description: "预检并导入 Excel，或按审核状态导出知识库。", icon: "M12 3v12m-4-4 4 4 4-4M4 15v5h16v-5" },
};
const libraries = [
  { id: "services", label: "园区服务知识库", icon: "M5 3h10l4 4v14H5zm9 0v5h5M8 12h8m-8 4h8" },
  { id: "policies", label: "扶持政策知识库", icon: "M12 3a4 4 0 0 1 4 4v3h-8V7a4 4 0 0 1 4-4zm-6 7h12l2 4v4H4v-4zm-3 10h18" },
  { id: "companies", label: "企业信息库", icon: "M3 21h18M5 21V7l8-4v18m0-12h6v12M8 9v1m0 3v1m0 3v1m8-5v1m0 3v1" },
  { id: "research", label: "科研成果库", icon: "M9 3h6m-5 0v7L5 18a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-8V3M7.5 14h9" },
].map(group => ({ ...group, statsKey: group.label,
  label: { services: "园区服务", policies: "扶持政策", companies: "企业", research: "师资与科研成果" }[group.id] }));
const statuses = {
  pending: "待审核", approved: "已通过", ignored: "已忽略",
  running: "运行中", succeeded: "已完成", partial: "未完全完成", failed: "失败",
  cancelling: "正在中止", cancelled: "已中止",
};
const time = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const numberFormat = new Intl.NumberFormat("zh-CN");

const shell = {
  data() {
    return {
      pages, libraries, navigation: Object.entries(pages).map(([id, value]) => ({ id, ...value })),
      page: "dashboard", schema: {}, researchKinds: ["faculty", "patents", "papers", "projects"],
      modal: "", modalTitle: "", modalError: "", editingId: null, draft: {}, saving: false,
      confirmation: null, confirmationToken: 0, error: "", notice: "", timer: null, noticeTimer: null,
    };
  },
  methods: {
    recordCount(value, kind = this.kind) { return this.formatNumber(value) + (kind === "papers" ? " 篇" : " 条"); },
    statusName(key) { return statuses[key] || key; },
    formatTime(value, compact = false) {
      const stamp = value ? new Date(value) : null;
      return stamp && Number.isFinite(stamp.getTime()) ? (compact ? clock : time).format(stamp) : "—";
    },
    formatNumber(value) {
      if (value == null || (typeof value === "string" && !value.trim())) return "—";
      const number = Number(value);
      return Number.isFinite(number) ? numberFormat.format(number) : "—";
    },
    safeLink(value) {
      try {
        const url = new URL(value);
        return ["http:", "https:"].includes(url.protocol) ? url.href : "";
      } catch { return ""; }
    },
    showNotice(message) {
      this.notice = message;
      clearTimeout(this.noticeTimer);
      this.noticeTimer = setTimeout(() => { this.notice = ""; }, 4400);
    },
    setAddress(hash, replace = false) {
      if (location.hash !== hash) {
        this.cancelConfirmation();
        history[replace ? "replaceState" : "pushState"]({}, "", hash);
      }
      this.routeHash = hash;
    },
    async navigate(target, params = {}) {
      this.cancelConfirmation();
      const hash = target === "library" && !params.kind ? this.libraryAddress() : writeRoute(target, params);
      this.setAddress(hash);
      await this.restoreRoute(hash, params.filter);
    },
    async restoreRoute(hash, runFilter = "") {
      this.cancelConfirmation();
      this.closeRecordSession();
      const route = readRoute(hash);
      const target = route.page;
      this.page = target;
      this.error = "";
      if (target === "dashboard") await this.loadDashboard();
      if (target === "units") await this.loadUnits();
      if (target === "sources") {
        this.sourceTab = route.tab;
        this.sourceRunFilter = route.filter || runFilter;
        if (route.run) await this.selectRun(route.run);
        else if (route.tab === "runs") { this.activeRun = null; this.runInfo = null; this.runLogs = []; }
        await this.loadSources();
        await this.selectLatestRun();
      }
      if (target === "library") {
        const { page, number, pageSize, ...filters } = route;
        Object.assign(this, filters);
        this.searchText = this.query;
        this.syncYearDraft();
        this.listSize = pageSize;
        this.offset = (number - 1) * pageSize;
        await Promise.all([this.loadRecords(), this.kind === "papers" ? this.loadPaperTask() : null,
          this.researchKinds.includes(this.kind) ? this.ensureUnits() : null]);
      }
      if (target === "export") {
        this.exchangeTab = route.tab;
        this.importPolicy = { can_preview: false, can_write: false };
        try { this.importPolicy = await api("import/status"); }
        catch (err) { this.error = err.message; }
      }
    },
    async showDialog(modal, title, token = ++this.recordSession) {
      if (token !== this.recordSession) return;
      this.modal = modal; this.modalTitle = title; this.modalError = "";
      await this.$nextTick();
      if (token !== this.recordSession) return;
      if (!this.$refs.dialog.open) this.$refs.dialog.showModal();
    },
    askConfirm(title, message, action, cancel = "取消", token = null) {
      if (this.confirmation) return Promise.resolve(false);
      token ??= ++this.confirmationToken;
      return new Promise(resolve => {
        this.confirmation = { title, message, action, cancel, resolve, token, origin: document.activeElement };
        this.$nextTick(() => {
          if (this.confirmation?.token === token) this.$refs.confirmDialog.showModal();
        });
      });
    },
    answerConfirm(accepted) {
      const confirmation = this.confirmation;
      if (!confirmation) return;
      this.confirmation = null;
      if (this.$refs.confirmDialog?.open) this.$refs.confirmDialog.close();
      confirmation.origin?.focus();
      confirmation.resolve(accepted);
    },
    cancelConfirmation() {
      this.confirmationToken++;
      this.answerConfirm(false);
    },
    finishConfirm(event) {
      if (!event.target.open) this.answerConfirm(false);
    },
    async saveModal() {
      if (this.modal === "tombstones") return;
      if (this.saving || this.uploading) return;
      const { modal: mode, editingId: existing, editKind: kind } = this;
      const token = mode === "record" ? ++this.recordSession : null;
      this.modalError = ""; this.saving = true;
      try {
        if (mode === "full") {
          await this.startRun(existing, "full", this.draft.unlimited, [], false, null, this.draft.policyPages);
          return;
        }
        const routes = { unit: "units", record: "records/" + kind, source: "sources" };
        const saved = await api(routes[mode] + (existing ? "/" + existing : ""), existing ? "PATCH" : "POST",
                  mode === "record" ? this.recordChanges() : mode === "source" ? this.sourceChanges() : this.draft);
        if (mode === "record") {
          if (token !== this.recordSession) return;
          await this.showRecord(saved, kind, "read", token);
          if (token !== this.recordSession) return;
        } else this.$refs.dialog.close();
        if (mode === "source") {
          this.updateSource(saved);
          delete this.sourceDrafts[existing];
          await this.loadSources();
        }
        if (mode === "unit" || this.page === "units") {
          if (mode === "unit") await this.loadUnits();
          else await this.loadUnitAssets();
          if (token !== null && token !== this.recordSession) return;
        }
        if (this.page === "library") {
          await this.loadRecords();
          if (token !== null && token !== this.recordSession) return;
        }
        this.showNotice("已保存");
      } catch (err) {
        if (token === null) this.modalError = err.message;
        else this.recordRequestFailed(token, err);
      }
      finally { if (token === null || token === this.recordSession) this.saving = false; }
    },
  },
};

function addBindings(target, bindings, owners, module, section) {
  const owner = `${module}.${section}`;
  for (const [key, value] of Object.entries(bindings)) {
    if (owners.has(key)) throw new Error(`工作台绑定重复：${key}（${owners.get(key)} / ${owner}）`);
    owners.set(key, owner);
    target[key] = value;
  }
}

export function composeWorkbench(modules) {
  const computed = {}, methods = {}, owners = new Map();
  const slices = Object.entries(modules);
  for (const [name, slice] of slices) {
    addBindings(computed, slice.computed || {}, owners, name, "computed");
    addBindings(methods, slice.methods || {}, owners, name, "methods");
  }
  return {
    data() {
      const state = {}, stateOwners = new Map(owners);
      for (const [name, slice] of slices) addBindings(state, slice.data?.() || {}, stateOwners, name, "data");
      return state;
    },
    computed,
    methods,
  };
}

Vue.createApp({
  ...composeWorkbench({ shell, dashboard, units, sources, library, drawer, drawerRelations, exchange }),
  async mounted() {
    try { this.schema = await api("schema"); } catch (err) { this.error = err.message; }
    this.routeHash = location.hash;
    this.onHash = async () => {
      const requested = location.hash;
      this.cancelConfirmation();
      if (requested === this.routeHash) return;
      const canLeave = await this.canLeaveDialog();
      if (requested !== location.hash) return;
      if (!canLeave) {
        history.replaceState({}, "", this.routeHash || "#dashboard");
        return;
      }
      if (this.modal !== "record" && this.$refs.dialog.open) this.$refs.dialog.close();
      this.routeHash = requested;
      await this.restoreRoute(requested);
    };
    this.onUnload = event => { if (this.recordDirty()) { event.preventDefault(); event.returnValue = ""; } };
    window.addEventListener("hashchange", this.onHash);
    window.addEventListener("beforeunload", this.onUnload);
    await this.restoreRoute(this.routeHash);
    this.timer = setInterval(() => {
      if (this.page === "sources" && !document.hidden) this.loadSources();
      if (this.page === "library" && this.kind === "papers" && !document.hidden) this.loadPaperTask();
    }, 3000);
  },
  beforeUnmount() {
    this.cancelConfirmation();
    clearInterval(this.timer);
    clearTimeout(this.noticeTimer);
    window.removeEventListener("hashchange", this.onHash);
    window.removeEventListener("beforeunload", this.onUnload);
  },
}).mount("#app");
