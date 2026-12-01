import { api, downloadFile, jsonResponse } from "./api.js";
import { columnLabels, coreLabels, recordColumns } from "./columns.js";
import { cronLabel, readCron, weekdays, writeCron } from "./cron.js";
import { pageSizes, readRoute, writeRoute } from "./route.js";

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
const sourceLabels = {
  ecnu_faculty: "华东师大师资与院系",
  ecnu_openalex_papers: "华东师大论文 · OpenAlex",
  ecnu_science_park: "华东师大国家大学科技园",
  ecnu_kjc_transfer: "华东师大科技处 · 专利与成果转化",
  shanghai_policies: "扶持政策 · 科技园与上海市",
  ecnu_lens_patents: "华东师大专利 · Lens",
  ecnu_lens_scholar: "华东师大论文 · Lens",
};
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
const clone = value => JSON.parse(JSON.stringify(value));
const blankList = () => ({ total: 0, items: [] });
const compare = (left, right) => JSON.stringify(left ?? null) === JSON.stringify(right ?? null);

Vue.createApp({
  data() {
    return {
      pages, libraries, navigation: Object.entries(pages).map(([id, value]) => ({ id, ...value })),
      page: "dashboard", schema: {}, dashboard: {}, dashboardUnavailable: false, dashboardReadAt: "",
      units: [], selectedUnit: null, collapsed: {}, unitPickerOpen: true,
      researchKinds: ["faculty", "patents", "papers", "projects"],
      unitTypes: ["学部", "书院", "学院", "系", "研究机构", "直属单位", "学校"],
      unitKind: "faculty", unitOffset: 0, unitRecords: blankList(), pageSize: 20, unitQuery: "", pickerQuery: "",
      sources: [], sourcesReady: false, sourceTab: "plan", sourceDrafts: {}, sourceSaving: {}, sourceErrors: {},
      sourceRevision: 0, sourceRunFilter: "", runs: [], activeRun: null, runInfo: null, runLogs: [], polling: false,
      startingSources: [], weekdays,
      researchRefresh: {}, retryingResearch: false, sourceDefaults: {}, sourceOverrides: {}, sourceInitialOptions: {},
      library: "services", kind: "services", query: "", searchText: "", review: "", reviews: ["pending", "approved", "ignored"],
      offset: 0, listSize: 20, pageSizes, coreLabels, coreState: "all",
      records: blankList(), excelKind: "all", exportKind: "services", exportReview: "", exportScope: "all",
      exchangeTab: "import", exportFormat: "xlsx", downloading: {},
      selectedRecords: [], appliedFilter: {}, appliedKind: "", recordRequest: 0, unitScope: "all", profileState: "all",
      selectAllMatches: false, recordsLoading: false, paperTask: null, paperTaskBusy: false, paperTaskPolling: false,
      drawerStack: [], recordMode: "read", drawerOrigin: null, reviewCursor: null, confirmation: null,
      strictExport: false, reviewingBulk: false,
      importFile: null, importReview: "pending", overwriteReview: false, importResult: null, importBusy: false, importError: "",
      importPolicy: { can_preview: false, can_write: false },
      dragImport: false, dragOriginal: false,
      originals: [], uploading: false, related: {},
      allowRecrawl: false, tombstoneRows: [], tombstoneBusy: false,
      metrics: [{ id: "inserted", label: "新增" }, { id: "updated", label: "更新" }, { id: "failed", label: "失败" }],
      selectedMetric: "inserted", selectedDay: "", modal: "", modalTitle: "", modalError: "", editKind: "",
      editingId: null, original: null, draft: {}, saving: false, error: "", notice: "", timer: null, noticeTimer: null,
      optionLabels: {
        max_units: "院系数量上限", max_teachers_per_unit: "每院系人数上限", max_papers: "论文数量上限",
        publication_year: "发表年份", sync_strategy: "论文增量策略", from_updated_date: "更新日期起点",
        max_news_pages: "新闻列表页数上限", max_news_items: "新闻篇数上限",
        skip_recent_days: "跳过近期已采天数", max_patents: "专利数量上限",
        max_notices: "公示数量上限", max_policies: "政策数量上限", from_date: "公开日期起点",
        sort_order: "公开日期排序", download_attachments: "自动获取原件",
      },
    };
  },
  computed: {
    activeUnit() { return this.units.find(unit => unit.id === this.selectedUnit); },
    unitEligibility() {
      const result = new Map();
      const groups = new Map();
      for (const unit of this.units) {
        if (!groups.has(unit.parent_id)) groups.set(unit.parent_id, []);
        groups.get(unit.parent_id).push(unit);
      }
      const visit = unit => {
        const child = (groups.get(unit.id) || []).map(visit).some(Boolean);
        const enabled = unit.enabled && (Boolean(unit.faculty_url) || child);
        result.set(unit.id, enabled);
        return enabled;
      };
      (groups.get(null) || []).forEach(visit);
      return result;
    },
    directoryHint() { return this.units.find(unit => unit.id === this.activeUnit?.directory_hint); },
    selectedPage() { return this.records.items.length > 0 && this.records.items.every(item => this.recordSelected(item.id)); },
    paperTaskActive() { return this.isPaperTaskActive(this.paperTask); },
    selectionCurrent() { return !this.recordsLoading && this.appliedKind === this.kind &&
      compare(this.appliedFilter, this.libraryFilters()); },
    selectionCount() { return this.selectAllMatches ? this.records.total : this.selectedRecords.length; },
    visibleRuns() { return this.sourceRunFilter === "running" ? this.runs.filter(run =>
      run.status === "running" || run.id === this.activeRun) : this.runs; },
    filterSummary() {
      const f = this.appliedFilter;
      return [f.q && `“${f.q}”`, f.review && this.statusName(f.review), f.unit_scope === "academic" && "仅教学科研院系",
        f.profile_state && f.profile_state !== "all" && ({ complete: "非空壳", bare: "空壳",
          bare_with_outputs: "空壳且有产出", bare_no_outputs: "空壳且无产出" })[f.profile_state],
        f.core_problem_state && f.core_problem_state !== "all" && coreLabels[f.core_problem_state]].filter(Boolean);
    },
    detailFields() {
      const priority = { faculty: ["所属学院/系", "职称", "研究方向关键词", "研究方向详述", "代表性成果"],
        papers: ["技术摘要", "解决的核心问题", "作者", "第一作者", "发表年份"] }[this.editKind] || [];
      const fields = this.schema[this.editKind]?.fields || [];
      const rank = name => priority.includes(name) ? priority.indexOf(name) : priority.length;
      return [...fields].sort((a, b) => rank(a.name) - rank(b.name));
    },
    legacyImages() {
      if (this.editKind !== "services") return [];
      const urls = String(this.draft.values?.["文档正文"] || "").split("\n")
        .map(line => line.match(/^\[原页图片\]\s+(https:\/\/\S+)\s*$/)?.[1]).filter(Boolean);
      return [...new Set(urls)].filter(value => {
        try {
          const url = new URL(value);
          return url.hostname.endsWith(".ecnu.edu.cn") &&
            !this.originals.some(file => file.source_url === value && file.fetch_status === "downloaded");
        } catch { return false; }
      });
    },
    tree() {
      const groups = new Map(), rows = [];
      for (const item of this.units) {
        if (!groups.has(item.parent_id)) groups.set(item.parent_id, []);
        groups.get(item.parent_id).push(item);
      }
      const visit = (parent, depth) => {
        for (const item of groups.get(parent) || []) {
          rows.push({ ...item, depth, hasChildren: groups.has(item.id) });
          if (!this.collapsed[item.id]) visit(item.id, depth + 1);
        }
      };
      visit(null, 0);
      return rows;
    },
    filteredTree() {
      const needle = this.unitQuery.trim().toLowerCase();
      if (!needle) return this.tree;
      const byId = new Map(this.units.map(u => [u.id, u]));
      const keep = new Set();
      for (const unit of this.units) {
        if (unit.name.toLowerCase().includes(needle) || (unit.type || "").toLowerCase().includes(needle)) {
          let cur = unit;
          while (cur && !keep.has(cur.id)) {
            keep.add(cur.id);
            cur = byId.get(cur.parent_id);
          }
        }
      }
      const groups = new Map(), rows = [];
      for (const item of this.units) {
        if (!keep.has(item.id)) continue;
        if (!groups.has(item.parent_id)) groups.set(item.parent_id, []);
        groups.get(item.parent_id).push(item);
      }
      const visit = (parent, depth) => {
        for (const item of groups.get(parent) || []) {
          rows.push({ ...item, depth, hasChildren: groups.has(item.id) });
          visit(item.id, depth + 1);
        }
      };
      visit(null, 0);
      return rows;
    },
    activeUnitPath() {
      if (!this.activeUnit) return [];
      const byId = new Map(this.units.map(u => [u.id, u]));
      const trail = [];
      let cur = this.activeUnit;
      const seen = new Set();
      while (cur && !seen.has(cur.id)) {
        seen.add(cur.id);
        trail.unshift(cur);
        cur = byId.get(cur.parent_id);
      }
      return trail;
    },
    filteredPickerUnits() {
      const needle = this.pickerQuery.trim().toLowerCase();
      if (!needle) return this.units;
      const picked = new Set(this.draft.org_unit_ids || []);
      return this.units.filter(u => picked.has(u.id) || u.name.toLowerCase().includes(needle));
    },
    anyRunning() {
      return this.startingSources.length > 0 ||
        this.sources.some(source => source.running) ||
        (this.dashboard.recent || []).some(run => run.status === "running");
    },
    coveragePercent() {
      const eligible = Number(this.dashboard.eligible || 0);
      if (!eligible) return 0;
      return Math.min(100, Math.round((Number(this.dashboard.covered || 0) / eligible) * 1000) / 10);
    },
    currentPage() { return Math.floor(this.offset / this.listSize) + 1; },
    totalPages() { return Math.max(1, Math.ceil((this.records.total || 0) / this.listSize)); },
    unitCurrentPage() { return Math.floor(this.unitOffset / this.pageSize) + 1; },
    unitTotalPages() { return Math.max(1, Math.ceil((this.unitRecords.total || 0) / this.pageSize)); },
    hasLibraryFilter() {
      return Boolean(this.query.trim() || this.review || this.kind === "papers" && this.coreState !== "all" ||
        this.kind === "faculty" && (this.unitScope !== "all" || this.profileState !== "all"));
    },
    trendRange() {
      const values = this.dashboard.trend;
      return values?.length ? values[0].date.slice(5) + " 至 " + values.at(-1).date.slice(5) : "";
    },
    chartTicks() {
      const largest = Math.max(0, ...(this.dashboard.trend || []).map(day => day[this.selectedMetric]));
      const step = Math.max(1, Math.ceil(largest / 4));
      return [4, 3, 2, 1, 0].map(i => i * step);
    },
    metricLabel() { return this.metrics.find(item => item.id === this.selectedMetric).label; },
  },
  async mounted() {
    try { this.schema = await api("schema"); } catch (err) { this.error = err.message; }
    this.routeHash = location.hash;
    await this.restoreRoute(this.routeHash);
    this.timer = setInterval(() => {
      if (this.page === "sources" && !document.hidden) this.loadSources();
      if (this.page === "library" && this.kind === "papers" && !document.hidden) this.loadPaperTask();
    }, 3000);
    this.onHash = async () => {
      const requested = location.hash;
      if (requested === this.routeHash) return;
      if (!await this.canLeaveDialog()) {
        history.replaceState({}, "", this.routeHash || "#dashboard");
        return;
      }
      this.$refs.dialog.close();
      this.routeHash = requested;
      await this.restoreRoute(requested);
    };
    this.onUnload = event => { if (this.recordDirty()) { event.preventDefault(); event.returnValue = ""; } };
    window.addEventListener("hashchange", this.onHash);
    window.addEventListener("beforeunload", this.onUnload);
  },
  beforeUnmount() {
    clearInterval(this.timer);
    clearTimeout(this.noticeTimer);
    window.removeEventListener("hashchange", this.onHash);
    window.removeEventListener("beforeunload", this.onUnload);
  },
  methods: {
    sourceName(key) { return this.sources.find(source => source.id === key)?.label ||
      this.dashboard.source_labels?.[key] || sourceLabels[key] || "历史采集来源"; },
    cronLabel, columnLabels,
    readSimpleSchedule(source) { return readCron(source.cron); },
    rowColumns(record) { return recordColumns(this.kind, record, this.unitName); },
    cleanBatch(source) {
      return Boolean(source.last_batch_at && source.latest_run?.finished_at === source.last_batch_at);
    },
    sourceSync(source) {
      if (source.id === "ecnu_openalex_papers" && this.paperWindow(source)) {
        return this.cleanBatch(source) ? "本批已完成，整轮尚未结束" : "整轮尚未结束";
      }
      return source.last_synced_at ? "完整同步 " + this.formatTime(source.last_synced_at) : "尚无完整同步记录";
    },
    statusName(key) { return statuses[key] || key; },
    paperWindow(source) {
      const options = source.options || {};
      const strategy = options.from_updated_date ? "updated" : options.sync_strategy || "publication";
      const year = options.publication_year ?? null, order = options.sort_order || "desc";
      const windows = Object.entries(source.cursor_json || {}).filter(([, data]) => data.inflight)
        .map(([key, data]) => ({ strategy: key.split(":")[0], ...data.inflight }))
        .filter(item => item.order === order && item.signature?.[1] === year)
        .sort((a, b) => String(b.saved_at || "").localeCompare(String(a.saved_at || "")));
      return windows.find(item => item.strategy === strategy &&
        (strategy !== "updated" || item.signature[2] === (options.from_updated_date || null))) ||
        (strategy === "updated" ? windows.find(item => item.strategy === "publication") : undefined);
    },
    runStatus(run) { return run?.status === "running" && run.cancel_requested_at ? "cancelling" : run?.status; },
    originalStatus(status) { return { downloaded: "已归档", manual: "人工上传", link_only: "仅链接", failed: "获取失败" }[status]; },
    logLevel(key) { return { info: "信息", warning: "提示", error: "错误" }[key] || key; },
    formatTime(value, compact = false) {
      const stamp = value ? new Date(value) : null;
      return stamp && Number.isFinite(stamp.getTime()) ? (compact ? clock : time).format(stamp) : "—";
    },
    safeLink(value) {
      try {
        const url = new URL(value);
        return ["http:", "https:"].includes(url.protocol) ? url.href : "";
      } catch { return ""; }
    },
    barHeight(value) { return value ? (value / this.chartTicks[0] * 100) + "%" : "2px"; },
    showNotice(message) {
      this.notice = message;
      clearTimeout(this.noticeTimer);
      this.noticeTimer = setTimeout(() => { this.notice = ""; }, 4400);
    },
    setAddress(hash, replace = false) {
      if (location.hash !== hash) history[replace ? "replaceState" : "pushState"]({}, "", hash);
      this.routeHash = hash;
    },
    libraryAddress() {
      const { q, review, unit_scope, profile_state, core_problem_state } = this.libraryFilters();
      return writeRoute("library", { kind: this.kind, q, review, unit_scope: unit_scope === "academic" ? unit_scope : "",
        profile_state: profile_state === "all" ? "" : profile_state,
        core_problem_state: core_problem_state === "all" ? "" : core_problem_state,
        page: this.currentPage === 1 ? "" : this.currentPage, size: this.listSize === 20 ? "" : this.listSize });
    },
    async navigate(target, params = {}) {
      const hash = target === "library" ? this.libraryAddress() : writeRoute(target, params);
      this.setAddress(hash);
      await this.restoreRoute(hash, params.filter);
    },
    async restoreRoute(hash, runFilter = "") {
      const route = readRoute(hash);
      const target = route.page;
      this.page = target;
      this.error = "";
      if (target === "dashboard") await this.loadDashboard();
      if (target === "units") await this.loadUnits();
      if (target === "sources") {
        this.sourceTab = route.tab;
        this.sourceRunFilter = runFilter;
        if (route.run) await this.selectRun(route.run);
        else if (route.tab === "runs") { this.activeRun = null; this.runInfo = null; this.runLogs = []; }
        await this.loadSources();
      }
      if (target === "library") {
        const { page, number, pageSize, ...filters } = route;
        Object.assign(this, filters);
        this.searchText = this.query;
        this.listSize = pageSize;
        this.offset = (number - 1) * pageSize;
        await Promise.all([this.loadRecords(), this.kind === "papers" ? this.loadPaperTask() : null,
          this.kind === "faculty" ? this.ensureUnits() : null]);
      }
      if (target === "export") {
        this.exchangeTab = route.tab;
        this.importPolicy = { can_preview: false, can_write: false };
        try { this.importPolicy = await api("import/status"); }
        catch (err) { this.error = err.message; }
      }
    },
    async loadDashboard() {
      if (this.page === "dashboard") this.error = "";
      try {
        this.dashboard = await api("dashboard");
        this.dashboardUnavailable = false;
        this.dashboardReadAt = new Date().toISOString();
      } catch (err) {
        this.dashboardUnavailable = true;
        this.error = err.message;
      }
    },
    async seedExample() {
      try {
        const result = await api("demo/seed", "POST", {});
        await this.loadDashboard();
        this.showNotice(result.inserted ? "已载入内置示例" : "内置示例已存在");
      } catch (err) { this.error = err.message; }
    },
    async loadUnits() {
      try {
        this.units = await api("units");
        if (!this.activeUnit) this.selectedUnit = this.units[0]?.id ?? null;
        await this.loadUnitRecords();
      } catch (err) { this.error = err.message; }
    },
    coordinateUnit() { return [this.selectedUnit, this.unitKind, this.unitOffset].join(":"); },
    unitName(id) { return this.units.find(unit => unit.id === id)?.name || ""; },
    async loadUnitRecords() {
      if (!this.activeUnit) { this.unitRecords = blankList(); return; }
      const position = this.coordinateUnit();
      try {
        const result = await api("records/" + this.unitKind + "?" + new URLSearchParams({
          unit_id: this.selectedUnit, limit: this.pageSize, offset: this.unitOffset,
        }));
        if (position === this.coordinateUnit()) {
          if (result.total > 0 && !result.items.length && this.unitOffset > 0) {
            this.unitOffset = Math.max(0, Math.floor((result.total - 1) / this.pageSize) * this.pageSize);
            await this.loadUnitRecords();
            return;
          }
          this.unitRecords = result;
        }
      } catch (err) { this.error = err.message; }
    },
    selectUnit(id) {
      this.selectedUnit = id; this.unitOffset = 0; this.unitRecords = blankList();
      this.unitPickerOpen = false; this.loadUnitRecords();
    },
    chooseUnitKind(kind) { this.unitKind = kind; this.unitOffset = 0; this.unitRecords = blankList(); this.loadUnitRecords(); },
    turnUnit(direction) { this.unitOffset = Math.max(0, this.unitOffset + direction * this.pageSize); this.loadUnitRecords(); },
    toggleBranch(id) { this.collapsed[id] = !this.collapsed[id]; },
    expandAllUnits() { this.collapsed = {}; },
    collapseAllUnits() {
      const next = {};
      for (const unit of this.units) {
        if (unit.parent_id !== null) next[unit.id] = true;
      }
      this.collapsed = next;
    },
    isFieldLocked(name) { return Boolean(this.original?.locked_fields?.includes(name)); },
    lockedFieldCount(item) { return (item.locked_fields || []).filter(k => !k.startsWith("@")).length; },
    clearLibraryFilters() {
      this.query = ""; this.searchText = ""; this.review = ""; this.unitScope = "all"; this.profileState = "all"; this.coreState = "all";
      this.applyFilters();
    },
    async ensureUnits() {
      if (this.units.length) return;
      try { this.units = await api("units"); } catch (err) { this.error = err.message; }
    },
    applyFilters() { this.offset = 0; return this.loadRecords("push"); },
    searchLibrary() { this.query = this.searchText.trim(); return this.applyFilters(); },
    changeListPage(direction) {
      this.offset = Math.max(0, this.offset + direction * this.listSize);
      return this.loadRecords("push");
    },
    async toggleUnit() {
      try {
        const unit = this.activeUnit;
        await api("units/" + unit.id, "PATCH", { enabled: !unit.enabled });
        await this.loadUnits();
      } catch (err) { this.error = err.message; }
    },
    async loadSources() {
      if (this.polling) return;
      this.polling = true;
      const revision = this.sourceRevision;
      try {
        const [sources, runs, refresh] = await Promise.all([api("sources"), api("runs"), api("research-refresh")]);
        if (revision === this.sourceRevision) this.sources = sources;
        this.sourcesReady = true;
        this.runs = this.sourceRunFilter === "running"
          ? [...new Map([...sources.map(source => source.latest_run).filter(run => run?.status === "running"), ...runs]
            .map(run => [run.id, run])).values()] : runs;
        this.researchRefresh = refresh;
        if (this.sourceTab === "runs" && this.activeRun) await this.loadLogs(this.activeRun);
      } catch (err) { this.error = err.message; }
      finally { this.polling = false; }
    },
    openPlanEditor(source) {
      if (this.sourceSaving[source.id]) return;
      if (this.sourceDrafts[source.id]) { delete this.sourceDrafts[source.id]; return; }
      const values = readCron(source.cron);
      this.sourceErrors[source.id] = "";
      this.sourceDrafts[source.id] = values || { frequency: "custom", weekday: 1, time: "04:00" };
    },
    updateSource(source) {
      this.sourceRevision++;
      this.sources = this.sources.map(item => item.id === source.id ? { ...item, ...source } : item);
    },
    async savePlan(source, enabled, edited = false) {
      const id = source.id;
      if (this.sourceSaving[id]) return;
      this.sourceSaving[id] = true;
      this.sourceErrors[id] = "";
      try {
        const sourceDraft = this.sourceDrafts[id];
        const cron = edited && sourceDraft.frequency !== "custom" ? writeCron(sourceDraft) : source.cron;
        const response = await api("sources/" + id, "PATCH", { enabled, cron });
        this.updateSource(response);
        if (edited) delete this.sourceDrafts[id];
      } catch (err) { this.sourceErrors[id] = err.message; }
      finally { this.sourceSaving[id] = false; }
    },
    async retryResearch() {
      this.retryingResearch = true;
      try {
        await api("research-refresh", "POST");
        this.researchRefresh = { ...this.researchRefresh, status: "pending" };
      } catch (err) {
        this.error = err.message;
      } finally {
        this.retryingResearch = false;
      }
    },
    researchStatusName(status) {
      return { idle: "尚未刷新", pending: "等待刷新", running: "正在刷新", succeeded: "已刷新",
        failed: "刷新失败", cancelled: "已取消" }[status] || "—";
    },
    async loadLogs(id) {
      const cursor = this.runLogs.at(-1)?.id || 0;
      const result = await api("runs/" + id + "/logs?after=" + cursor);
      if (id === this.activeRun && cursor === (this.runLogs.at(-1)?.id || 0)) {
        this.runInfo = result.run;
        this.runLogs = [...this.runLogs, ...result.logs].slice(-500);
      }
    },
    async selectRun(id) {
      this.activeRun = id;
      this.runInfo = null;
      this.runLogs = [];
      try { await this.loadLogs(id); } catch (err) { this.error = err.message; }
    },
    async openRun(id) {
      await this.navigate("sources", { tab: "runs", run: id });
    },
    isRunning(key) { return this.startingSources.includes(key) || this.sources.some(source => source.id === key && source.running); },
    async cancelRun() {
      if (!this.runInfo || this.runInfo.cancel_requested_at) return;
      try {
        await api("runs/" + this.runInfo.id + "/cancel", "POST");
        await this.loadLogs(this.runInfo.id);
        this.showNotice("已请求中止任务");
      } catch (err) { this.error = err.message; }
    },
    async startRun(id, mode = "incremental", unlimited = false, unitIDs = [], replay = false) {
      if (this.isRunning(id)) return;
      this.startingSources.push(id);
      try {
        const result = await api("sources/" + id + "/run", "POST", { mode, unlimited, unit_ids: unitIDs, replay_cache: replay });
        if (this.modal) this.$refs.dialog.close();
        await this.openRun(result.id);
        this.showNotice("采集任务已启动");
      } catch (err) {
        if (this.modal) this.modalError = err.message;
        else this.error = err.message;
      }
      finally { this.startingSources = this.startingSources.filter(key => key !== id); }
    },
    async openLibrary(group) {
      this.library = group;
      this.kind = group === "research" ? "faculty" : group;
      this.resetList();
      await this.navigate("library");
    },
    chooseLibrary(group) { this.openLibrary(group); },
    chooseKind(kind) {
      this.kind = kind;
      this.resetList();
      this.navigate("library");
    },
    resetList() {
      Object.assign(this, { query: "", searchText: "", review: "", offset: 0, unitScope: "all", profileState: "all", coreState: "all",
        records: blankList(), appliedKind: "" });
      this.clearSelection();
    },
    clearSelection() {
      this.selectedRecords = [];
      this.selectAllMatches = false;
    },
    libraryFilters() {
      const filters = { q: this.query.trim(), review: this.review };
      if (this.kind === "faculty") {
        filters.unit_scope = this.unitScope;
        filters.profile_state = this.profileState;
      }
      if (this.kind === "papers") filters.core_problem_state = this.coreState;
      return filters;
    },
    recordPosition() { return JSON.stringify([this.kind, this.libraryFilters(), this.offset, this.listSize]); },
    async loadRecords(address = "replace") {
      const requested = this.recordPosition();
      const request = ++this.recordRequest;
      const filters = this.libraryFilters();
      const sameScope = this.appliedKind === this.kind && compare(this.appliedFilter, filters);
      if (!sameScope) this.clearSelection();
      this.recordsLoading = true;
      try {
        const result = await api("records/" + this.kind + "?" + new URLSearchParams({
          ...filters, limit: this.listSize, offset: this.offset,
        }));
        if (request === this.recordRequest && requested === this.recordPosition()) {
          if (!result.items.length && this.offset > 0) {
            this.offset = Math.max(0, Math.floor((result.total - 1) / this.listSize) * this.listSize);
            await this.loadRecords(address);
            return;
          }
          this.records = result;
          this.appliedFilter = filters;
          this.appliedKind = this.kind;
          if (this.page === "library") this.setAddress(this.libraryAddress(), address === "replace");
        }
      } catch (err) {
        if (request === this.recordRequest) { this.appliedKind = ""; this.error = err.message; }
      } finally {
        if (request === this.recordRequest) this.recordsLoading = false;
      }
    },
    recordSelected(id) { return this.selectAllMatches || this.selectedRecords.includes(id); },
    selectRecord(id, checked) {
      this.selectedRecords = checked ? [...this.selectedRecords, id] : this.selectedRecords.filter(value => value !== id);
    },
    toggleSelection() {
      const pageIds = new Set(this.records.items.map(item => item.id));
      this.selectedRecords = this.selectedPage ? this.selectedRecords.filter(id => !pageIds.has(id)) :
        [...new Set([...this.selectedRecords, ...pageIds])];
    },
    isPaperTaskActive(task) { return ["running", "cancelling"].includes(task?.status); },
    async updatePaperTask(task) {
      const prior = this.paperTask;
      this.paperTask = task;
      if (task && !this.isPaperTaskActive(task) && (prior?.id !== task.id || this.isPaperTaskActive(prior)) &&
          this.page === "library" && this.kind === "papers") await this.loadRecords();
    },
    async loadPaperTask() {
      if (this.paperTaskPolling || this.paperTaskBusy) return;
      this.paperTaskPolling = true;
      const prior = this.paperTask;
      try {
        const task = await api("enrich/papers/jobs/current");
        if (!this.paperTaskBusy && prior === this.paperTask) await this.updatePaperTask(task);
      } catch (err) {
        if (this.page === "library" && this.kind === "papers") this.error = err.message;
      } finally { this.paperTaskPolling = false; }
    },
    async startPaperTask() {
      const count = this.selectionCount;
      if (this.kind !== "papers" || !this.selectionCurrent || this.paperTaskActive || this.paperTaskBusy || !count) return;
      if (!await this.askConfirm("提取核心问题", `将处理 ${count} 篇论文并覆盖已有核心问题，包括已人工保护的核心问题。没有技术摘要的论文会自动跳过。`, "开始提取")) return;
      this.paperTaskBusy = true;
      try {
        const scope = this.selectAllMatches ? { filtered: true, ...this.appliedFilter } : { ids: this.selectedRecords };
        await this.updatePaperTask(await api("enrich/papers/jobs", "POST", scope));
        this.clearSelection();
      } catch (err) { this.error = err.message; }
      finally { this.paperTaskBusy = false; }
    },
    async stopPaperTask() {
      if (this.paperTaskBusy || this.paperTask?.status !== "running") return;
      this.paperTaskBusy = true;
      try { await this.updatePaperTask(await api(`enrich/papers/jobs/${this.paperTask.id}/stop`, "POST")); }
      catch (err) { this.error = err.message; }
      finally { this.paperTaskBusy = false; }
    },
    async bulkReview(target) {
      if (this.reviewingBulk || !this.selectionCurrent) return;
      const filtered = this.selectAllMatches;
      const count = this.selectionCount;
      if (!count || !await this.askConfirm("批量审核",
        `将${filtered ? "当前筛选的" : "选中的"} ${count} 条记录设为「${this.statusName(target)}」。`, "确认更新")) return;
      this.reviewingBulk = true;
      try {
        const body = filtered ? { target, filtered, ...this.appliedFilter } : { target, ids: this.selectedRecords };
        const result = await api("records/" + this.kind + "/batch-review", "POST", body);
        this.clearSelection();
        await this.loadRecords();
        this.showNotice(`已更新 ${result.updated} 条记录`);
      } catch (err) { this.error = err.message; }
      finally { this.reviewingBulk = false; }
    },
    async quickReview(record, review) {
      try {
        await api("records/" + this.kind + "/" + record.id, "PATCH", { review_status: review, expected_updated_at: record.updated_at });
        await this.loadRecords();
        this.showNotice("审核状态已更新");
      } catch (err) { this.error = err.message; }
    },
    async showDialog(modal, title) {
      this.modal = modal; this.modalTitle = title; this.modalError = "";
      await this.$nextTick();
      if (!this.$refs.dialog.open) this.$refs.dialog.showModal();
    },
    askConfirm(title, message, action, cancel = "取消") {
      if (this.confirmation) return Promise.resolve(false);
      return new Promise(resolve => {
        this.confirmation = { title, message, action, cancel, resolve, origin: document.activeElement };
        this.$nextTick(() => this.$refs.confirmDialog.showModal());
      });
    },
    answerConfirm(accepted) { this.$refs.confirmDialog.close(accepted ? "accept" : "cancel"); },
    finishConfirm(event) {
      const confirmation = this.confirmation;
      this.confirmation = null;
      confirmation?.origin?.focus();
      confirmation?.resolve(event.target.returnValue === "accept");
    },
    recordDirty() {
      return this.modal === "record" && this.recordMode === "edit" && !compare(this.draft, this.initialDraft);
    },
    async canLeaveDialog() {
      if (this.uploading || this.saving) return false;
      return !this.recordDirty() || await this.askConfirm("放弃未保存的修改？",
        "离开后这次修改将被丢弃。", "放弃修改", "继续编辑");
    },
    async requestClose() {
      if (await this.canLeaveDialog()) this.$refs.dialog.close();
    },
    closeDialog() {
      if (this.$refs.dialog.open) return;
      const origin = this.drawerOrigin;
      this.modal = ""; this.modalError = ""; this.editingId = null;
      this.drawerStack = []; this.drawerOrigin = null; this.reviewCursor = null;
      if (origin) this.$nextTick(() => {
        if (origin.isConnected && ["library", "units"].includes(this.page)) origin.focus();
        else if (this.page === "library") document.getElementById("query")?.focus({ preventScroll: true });
      });
    },
    async openRecord(record, kind = this.kind, mode = "read", fromList = false) {
      this.drawerOrigin = document.activeElement;
      this.drawerStack = [];
      this.reviewCursor = fromList ? { kind, filters: { ...this.appliedFilter } } : null;
      await this.showRecord(record, kind, mode);
    },
    async showRecord(record, kind, mode = "read") {
      this.recordMode = record ? mode : "edit";
      this.editKind = kind;
      this.editingId = record?.id || null;
      this.original = record ? clone(record) : null;
      this.originals = [];
      this.related = {};
      this.allowRecrawl = false;
      this.pickerQuery = "";
      const values = record ? clone(record.values) : {};
      for (const section of this.schema[kind].sections) values[section.name] ||= [];
      this.draft = { values, review_status: record?.review_status || "pending", org_unit_id: record?.org_unit_id ?? null,
                     source_url: record?.source_url || "" };
      if (kind === "papers") {
        this.draft.org_unit_ids = clone(record?.org_unit_ids || []);
        delete this.draft.org_unit_id;
      }
      this.initialDraft = clone(this.draft);
      if (this.researchKinds.includes(kind)) await this.ensureUnits();
      await this.showDialog("record", record?.values[this.schema[kind].title] || "新增" + this.schema[kind].label);
      this.$refs.dialog.querySelector(".dialog-body")?.scrollTo(0, 0);
      this.$refs.dialog.querySelector("h2")?.focus({ preventScroll: true });
      if (record) {
        const original = this.original;
        const targets = { faculty: ["papers", "patents"], papers: ["faculty"], patents: ["faculty"] };
        for (const target of targets[kind] || []) this.loadRelated(target);
        try {
          const files = await api("records/" + kind + "/" + record.id + "/attachments");
          if (this.original === original && this.modal === "record") this.originals = files;
        } catch (err) { if (this.original === original && this.modal === "record") this.modalError = err.message; }
      }
    },
    async loadRelated(target, offset = 0) {
      const { editKind, editingId, original } = this;
      const previous = this.related[target] || { ...blankList(), offset: 0 };
      this.related[target] = { ...previous, loading: true, error: "" };
      try {
        const query = { offset };
        if (editKind === "faculty") query.target = target;
        const result = await api(`records/${editKind}/${editingId}/related?${new URLSearchParams(query)}`);
        if (this.original === original) {
          this.related[target] = { ...result, offset };
        }
      } catch (err) {
        if (this.original === original) this.related[target] = { ...previous, error: err.message };
      }
    },
    async openRelated(relatedKind, row) {
      const original = this.original;
      if (!await this.canLeaveDialog()) return;
      try {
        const record = await api(`records/${relatedKind}/${row.id}`);
        if (this.modal === "record" && this.original === original) {
          this.drawerStack.push({ kind: this.editKind, id: this.editingId,
            title: this.modalTitle, scroll: this.$refs.dialog.querySelector(".dialog-body")?.scrollTop });
          await this.showRecord(record, relatedKind);
        }
      } catch (err) { if (this.original === original) this.related[relatedKind].error = err.message; }
    },
    async backInDrawer() {
      if (!await this.canLeaveDialog()) return;
      const entry = this.drawerStack.at(-1);
      if (!entry) return;
      try {
        const record = await api(`records/${entry.kind}/${entry.id}`);
        if (this.drawerStack.at(-1) !== entry || this.modal !== "record") return;
        this.drawerStack.pop();
        await this.showRecord(record, entry.kind);
        this.$refs.dialog.querySelector(".dialog-body")?.scrollTo(0, entry.scroll || 0);
      } catch (err) { this.modalError = err.message; }
    },
    async reviewNext(approve) {
      if (this.saving || !this.reviewCursor || this.drawerStack.length || this.original?.review_status !== "pending") return;
      this.saving = true;
      this.modalError = "";
      try {
        const { kind, filters } = this.reviewCursor;
        const current = this.original;
        const result = await api(`records/${kind}?` + new URLSearchParams({
          ...filters, review: "pending", after_id: current.id, limit: 1,
        }));
        if (approve) {
          await api(`records/${kind}/${current.id}`, "PATCH", {
            review_status: "approved", expected_updated_at: current.updated_at,
          });
          await this.loadRecords();
        }
        if (result.items.length) {
          await this.showRecord(result.items[0], kind);
        } else {
          this.$refs.dialog.close();
          this.showNotice(approve ? "已通过，后面没有待审核记录" : "后面没有待审核记录");
        }
      } catch (err) { this.modalError = err.message; }
      finally { this.saving = false; }
    },
    async editPaperSample(sample) {
      try { await this.openRecord(await api("records/papers/" + sample.id), "papers", "edit"); }
      catch (err) { this.error = err.message; }
    },
    relationEvidence(value) {
      return { orcid: "ORCID", email: "署名邮箱", profile_doi: "教师主页成果 DOI",
        author_id: "已核对作者 ID", name_unit: "全名与署名院系", patent_unit: "专利同院系唯一姓名",
        unique_school_name: "校内姓名唯一",
        school_name: "全校科研教师唯一姓名", support_name: "支撑单位唯一姓名",
        co_inventors: "共同发明记录", coauthor: "已关联的合著论文",
        topic_match: "研究方向或论文主题", ipc_match: "已核对的专利分类" }[value] || value;
    },
    openUnit(unit, parent = null) {
      this.editingId = unit?.id || null;
      this.draft = unit ? { name: unit.name, type: unit.type, enabled: unit.enabled, parent_id: unit.parent_id,
        website_url: unit.website_url, faculty_url: unit.faculty_url } :
        { name: "", type: "学院", enabled: true, parent_id: parent, website_url: "", faculty_url: "" };
      this.showDialog("unit", unit ? "编辑院系" : "新增院系");
    },
    openSource(source) {
      this.editingId = source.id;
      this.sourceDefaults = clone(source.default_options || {});
      this.sourceOverrides = clone(source.option_overrides || {});
      this.sourceInitialOptions = clone(source.options);
      this.draft = clone({ enabled: source.enabled, cron: source.cron, options: source.options });
      this.showDialog("source", source.label + " · 采集配置");
    },
    restoreSourceDefaults() {
      this.sourceOverrides = {};
      this.sourceInitialOptions = clone(this.sourceDefaults);
      this.draft.options = clone(this.sourceDefaults);
    },
    sourceChanges() {
      const options = { ...this.sourceOverrides };
      for (const [key, value] of Object.entries(this.draft.options)) {
        if (!compare(value, this.sourceInitialOptions[key])) options[key] = value;
      }
      return { enabled: this.draft.enabled, cron: this.draft.cron, options };
    },
    confirmFull(source) {
      this.editingId = source.id;
      this.draft = { unlimited: false };
      this.showDialog("full", "全量采集");
    },
    recordChanges() {
      if (!this.original) {
        const draft = { ...this.draft };
        if (!draft.org_unit_ids?.length) delete draft.org_unit_ids;
        return draft;
      }
      const payload = { expected_updated_at: this.original.updated_at, values: {} };
      for (const [key, value] of Object.entries(this.draft.values)) {
        if (!compare(value, this.original.values[key] ?? (Array.isArray(value) ? [] : null))) payload.values[key] = value;
      }
      for (const key of ["review_status", "org_unit_id", "org_unit_ids", "source_url"]) {
        if (Object.hasOwn(this.draft, key) && !compare(this.draft[key], this.original[key])) payload[key] = this.draft[key];
      }
      return payload;
    },
    async uploadFiles(event) {
      this.dragOriginal = false;
      const files = Array.from(event.dataTransfer?.files || event.target.files || []);
      if (!this.editingId || !files.length || this.uploading) return;
      this.uploading = true;
      this.modalError = "";
      try {
        let duplicates = 0;
        for (const file of files) {
          const form = new FormData();
          form.append("file", file);
          form.append("expected_updated_at", this.original.updated_at);
          const response = await fetch(`/api/records/${this.editKind}/${this.editingId}/attachments`, { method: "POST", body: form });
          const result = await jsonResponse(response, "上传失败");
          if (result.duplicate) duplicates += 1;
          this.originals = result.attachment_list;
          for (const field of ["原始文件名", "政策附件"]) {
            if (Object.hasOwn(result.record.values, field) && compare(this.original.values[field], this.draft.values[field])) {
              this.draft.values[field] = result.record.values[field];
              this.initialDraft.values[field] = result.record.values[field];
            }
          }
          this.original = result.record;
          for (const [kind, list] of [[this.kind, this.records], [this.unitKind, this.unitRecords]]) {
            if (kind === this.editKind) {
              const index = list.items.findIndex(item => item.id === result.record.id);
              if (index !== -1) list.items[index] = { ...list.items[index], ...result.record };
            }
          }
        }
        this.showNotice(duplicates
          ? `保存 ${files.length - duplicates} 份原件，${duplicates} 份内容相同，已跳过。`
          : "原件已保存");
      } catch (err) { this.modalError = err.message; }
      finally {
        this.uploading = false;
        if (event.target instanceof HTMLInputElement) event.target.value = "";
      }
    },
    async removeRecord() {
      const blockRecrawl = !this.allowRecrawl;
      const detail = blockRecrawl ? "后续采集将跳过这条记录。" : "后续采集可重新入库。";
      if (this.saving || this.uploading || !await this.askConfirm("删除条目", "将删除记录及其原件引用。" + detail, "删除")) return;
      this.saving = true;
      try {
        await api(`records/${this.editKind}/${this.editingId}?` + new URLSearchParams({
          expected_updated_at: this.original.updated_at,
          block_recrawl: String(blockRecrawl),
        }), "DELETE");
        this.$refs.dialog.close();
        if (this.page === "units") await this.loadUnitRecords();
        if (this.page === "library") await this.loadRecords();
        this.showNotice("记录已删除");
      } catch (err) { this.modalError = err.message; }
      finally { this.saving = false; }
    },
    async openTombstones() {
      if (this.tombstoneBusy) return;
      const kind = this.kind;
      this.tombstoneRows = [];
      this.tombstoneBusy = true;
      try {
        await this.showDialog("tombstones", this.schema[kind].label + " · 重采拦截");
        const rows = await api("tombstones?" + new URLSearchParams({ kind }));
        if (this.modal === "tombstones") {
          const grouped = new Map(rows.map(row => [row.record_key || row.key, row]));
          this.tombstoneRows = Array.from(grouped.values());
        }
      } catch (err) {
        if (this.modal === "tombstones") this.modalError = err.message;
      } finally { this.tombstoneBusy = false; }
    },
    async restoreTombstone(row) {
      if (this.tombstoneBusy) return;
      this.tombstoneBusy = true;
      this.modalError = "";
      try {
        await api("tombstones/restore", "POST", { kind: row.kind, key: row.key });
        this.tombstoneRows = this.tombstoneRows.filter(item => item.key !== row.key);
        this.showNotice("已解除重采拦截");
      } catch (err) {
        if (this.modal === "tombstones") this.modalError = err.message;
      } finally { this.tombstoneBusy = false; }
    },
    async saveModal() {
      if (this.modal === "tombstones") return;
      if (this.saving || this.uploading) return;
      this.modalError = ""; this.saving = true;
      try {
        if (this.modal === "full") {
          await this.startRun(this.editingId, "full", this.draft.unlimited);
          return;
        }
        const existing = this.editingId;
        const mode = this.modal;
        const routes = { unit: "units", record: "records/" + this.editKind, source: "sources" };
        const saved = await api(routes[mode] + (existing ? "/" + existing : ""), existing ? "PATCH" : "POST",
                  mode === "record" ? this.recordChanges() : mode === "source" ? this.sourceChanges() : this.draft);
        if (mode === "record") await this.showRecord(saved, this.editKind);
        else this.$refs.dialog.close();
        if (mode === "source") {
          this.updateSource(saved);
          delete this.sourceDrafts[existing];
          await this.loadSources();
        }
        if (mode === "unit" || this.page === "units") await this.loadUnits();
        if (this.page === "library") await this.loadRecords();
        this.showNotice("已保存");
      } catch (err) { this.modalError = err.message; }
      finally { this.saving = false; }
    },
    async deleteUnit() {
      if (this.saving || !await this.askConfirm("删除院系", "将从院系目录移除此节点。", "删除")) return;
      this.saving = true;
      try {
        await api("units/" + this.editingId, "DELETE");
        this.$refs.dialog.close();
        await this.loadUnits();
        this.showNotice("已移除院系节点");
      } catch (err) { this.modalError = err.message; }
      finally { this.saving = false; }
    },
    chooseImportFile(file) {
      this.dragImport = false;
      if (this.importBusy) return;
      this.importResult = null;
      this.importError = file && !/\.xlsx$/i.test(file.name) ? "请选择 .xlsx 工作簿" : "";
      this.importFile = this.importError ? null : file;
    },
    async submitImport(dryRun) {
      if (!this.importFile || this.importBusy || !this.importPolicy.can_preview ||
          (!dryRun && !this.importPolicy.can_write)) return;
      this.importBusy = true;
      this.importError = "";
      this.importResult = null;
      try {
        const body = new FormData();
        body.append("file", this.importFile);
        body.append("dry_run", String(dryRun));
        body.append("review_status", this.importReview);
        body.append("overwrite_review", String(this.overwriteReview));
        const response = await fetch("/api/import/xlsx", { method: "POST", body });
        const result = await jsonResponse(response, "导入请求失败");
        this.importResult = result;
        if (result.committed) {
          this.showNotice("Excel 导入成功");
          await this.loadDashboard();
        }
      } catch (err) {
        this.importError = err.message;
      } finally {
        this.importBusy = false;
      }
    },
    async download(path, currentList = false) {
      const key = currentList ? "list" : "export";
      if (this.downloading[key] || currentList && !this.selectionCurrent) return;
      this.downloading[key] = true;
      this.error = "";
      try {
        const filters = currentList ? { ...this.appliedFilter, kind: this.kind } : { review: this.exportReview };
        if (path === "xlsx" && !currentList) filters.kind = this.excelKind;
        if (path === "bundle") filters.scope = this.exportScope;
        if (path === "xlsx" || path === "bundle") {
          if (!currentList && this.strictExport) filters.strict = "true";
        }
        const truncated = await downloadFile("export/" + path, filters);
        if (truncated) this.showNotice(path === "bundle"
          ? `${truncated} 条记录的 Excel 文本已截断，包内有完整 JSONL。`
          : `${truncated} 条记录含超长文本，完整内容可从 JSONL 或 ZIP 取得。`);
      } catch (err) { this.error = err.message; }
      finally { this.downloading[key] = false; }
    },
    async downloadTemplate() {
      if (this.downloading.template) return;
      this.downloading.template = true;
      try { await downloadFile("import/template"); }
      catch (err) { this.error = err.message; }
      finally { this.downloading.template = false; }
    },
  },
}).mount("#app");
