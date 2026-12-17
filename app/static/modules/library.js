import { api } from "../api.js";
import { columnLabels, coreLabels, recordColumns } from "../columns.js?v=application-status";
import { pageSizes, recordSorts, writeRoute, yearKinds } from "../route.js?v=relation-review";
import { blankList, clone, compare } from "./shared.js?v=workbench-modules";

const profileLabels = {
  all: "全部", complete: "有基础资料", bare: "基础资料全空",
  bare_with_outputs: "资料全空，但有论文或专利", bare_no_outputs: "资料全空，且暂无论文或专利",
};

function freezeSnapshot(value) {
  for (const child of Object.values(value)) {
    if (child && typeof child === "object") freezeSnapshot(child);
  }
  return Object.freeze(value);
}

export default {
  data() {
    return {
      profileLabels, library: "services", kind: "services", libraryUnitId: null,
      query: "", searchText: "", review: "", reviews: ["pending", "approved", "ignored"],
      offset: 0, listSize: 20, pageSizes, coreLabels, coreState: "all", linkReview: "all",
      yearKinds, recordSorts, yearFrom: null, yearTo: null, yearDraftFrom: "", yearDraftTo: "",
      yearFilterError: "", librarySort: "updated_desc", appliedSort: "updated_desc", pageJump: null,
      records: blankList(),
      selectedRecords: [], appliedFilter: {}, appliedKind: "", recordRequest: 0, unitScope: "all", profileState: "all",
      selectAllMatches: false, recordsLoading: false, paperTask: null, paperTaskBusy: false, paperTaskPolling: false,
      reviewingBulk: false, tombstoneRows: [], tombstoneBusy: false,
    };
  },
  computed: {
    selectedPage() { return this.records.items.length > 0 && this.records.items.every(item => this.recordSelected(item.id)); },
    paperTaskActive() { return this.isPaperTaskActive(this.paperTask); },
    selectionCurrent() { return !this.recordsLoading && this.appliedKind === this.kind &&
      this.appliedSort === this.librarySort && compare(this.appliedFilter, this.libraryFilters()); },
    selectionCount() { return this.selectAllMatches ? this.records.total : this.selectedRecords.length; },
    filterSummary() {
      const f = this.appliedFilter;
      const years = f.year_from != null && f.year_to != null ? `${f.year_from}–${f.year_to} 年`
        : f.year_from != null ? `${f.year_from} 年起` : f.year_to != null ? `截至 ${f.year_to} 年` : "";
      return [f.q && `“${f.q}”`, f.review && this.statusName(f.review),
        f.unit_id && (this.unitName(f.unit_id) || "院系 #" + f.unit_id), years, f.unit_scope === "academic" && "仅教学科研院系",
        f.profile_state && f.profile_state !== "all" && profileLabels[f.profile_state],
        f.core_problem_state && f.core_problem_state !== "all" && coreLabels[f.core_problem_state],
        f.link_review === "ambiguous" && "同名待核对", f.link_review === "legacy" && "含历史待核关联",
        f.link_review === "unlinked" && "未关联教师"].filter(Boolean);
    },
    currentPage() { return Math.floor(this.offset / this.listSize) + 1; },
    totalPages() { return Math.max(1, Math.ceil((this.records.total || 0) / this.listSize)); },
    hasLibraryFilter() {
      return Boolean(this.query.trim() || this.review || this.researchKinds.includes(this.kind) && this.libraryUnitId ||
        this.yearKinds.includes(this.kind) && (this.yearFrom != null || this.yearTo != null || this.linkReview !== "all") ||
        this.kind === "papers" && this.coreState !== "all" ||
        this.kind === "faculty" && (this.unitScope !== "all" || this.profileState !== "all"));
    },
  },
  methods: {
    columnLabels,
    rowColumns(record) { return recordColumns(this.kind, record, this.unitName); },
    libraryAddress() {
      const { q, review, unit_id, unit_scope, profile_state, core_problem_state, year_from, year_to, link_review } = this.libraryFilters();
      return writeRoute("library", { kind: this.kind, q, review, unit_id, unit_scope: unit_scope === "academic" ? unit_scope : "",
        year_from, year_to, sort: this.librarySort === "updated_desc" ? "" : this.librarySort,
        profile_state: profile_state === "all" ? "" : profile_state,
        core_problem_state: core_problem_state === "all" ? "" : core_problem_state, link_review,
        page: this.currentPage === 1 ? "" : this.currentPage, size: this.listSize === 20 ? "" : this.listSize });
    },
    clearLibraryFilters() {
      this.query = ""; this.searchText = ""; this.review = ""; this.unitScope = "all"; this.profileState = "all"; this.coreState = "all";
      this.linkReview = "all";
      this.libraryUnitId = null;
      this.yearFrom = this.yearTo = null;
      this.syncYearDraft();
      this.applyFilters();
    },
    applyFilters() { this.offset = 0; return this.loadRecords("push"); },
    syncYearDraft() {
      this.yearDraftFrom = String(this.yearFrom ?? "");
      this.yearDraftTo = String(this.yearTo ?? "");
      this.yearFilterError = "";
    },
    applyYears() {
      const from = this.yearDraftFrom.trim();
      const to = this.yearDraftTo.trim();
      if ([from, to].some(value => value && (!/^\d{4}$/.test(value) || Number(value) < 1600 || Number(value) > 2200))) {
        this.yearFilterError = "请输入 1600–2200 之间的年份。";
        return;
      }
      if (from && to && Number(from) > Number(to)) {
        this.yearFilterError = "起始年份不能晚于截止年份。";
        return;
      }
      this.yearFrom = from ? Number(from) : null;
      this.yearTo = to ? Number(to) : null;
      this.syncYearDraft();
      return this.applyFilters();
    },
    jumpToPage() {
      const value = String(this.pageJump ?? this.currentPage).trim();
      this.pageJump = null;
      if (!/^[+-]?\d+$/.test(value) || !this.selectionCurrent) return;
      const page = Math.max(1, Math.min(Number(value), this.totalPages));
      if (page === this.currentPage) return;
      this.offset = (page - 1) * this.listSize;
      return this.loadRecords("push");
    },
    searchLibrary() { this.query = this.searchText.trim(); return this.applyFilters(); },
    changeListPage(direction) {
      this.offset = Math.max(0, this.offset + direction * this.listSize);
      return this.loadRecords("push");
    },
    async openLibrary(group) {
      this.cancelConfirmation();
      this.library = group;
      this.kind = group === "research" ? "faculty" : group;
      this.resetList();
      this.libraryUnitId = null;
      await this.navigate("library");
    },
    chooseLibrary(group) { this.openLibrary(group); },
    chooseKind(kind) {
      this.cancelConfirmation();
      if (this.page !== "library" || !this.researchKinds.includes(this.kind)) this.libraryUnitId = null;
      this.kind = kind;
      this.resetList();
      this.navigate("library");
    },
    resetList() {
      Object.assign(this, { query: "", searchText: "", review: "", offset: 0, unitScope: "all", profileState: "all", coreState: "all",
        records: blankList(), appliedKind: "", yearFrom: null, yearTo: null, librarySort: "updated_desc", linkReview: "all" });
      this.syncYearDraft();
      this.clearSelection();
    },
    clearSelection() {
      this.selectedRecords = [];
      this.selectAllMatches = false;
    },
    libraryFilters() {
      const filters = { q: this.query.trim(), review: this.review };
      if (this.researchKinds.includes(this.kind) && this.libraryUnitId != null) filters.unit_id = this.libraryUnitId;
      if (this.kind === "faculty") {
        filters.unit_scope = this.unitScope;
        filters.profile_state = this.profileState;
      }
      if (this.kind === "papers") filters.core_problem_state = this.coreState;
      if (this.yearKinds.includes(this.kind)) {
        if (this.yearFrom != null) filters.year_from = this.yearFrom;
        if (this.yearTo != null) filters.year_to = this.yearTo;
        if (this.linkReview !== "all") filters.link_review = this.linkReview;
      }
      return filters;
    },
    recordPosition() { return JSON.stringify([this.kind, this.libraryFilters(), this.librarySort, this.offset, this.listSize]); },
    async loadRecords(address = "replace") {
      const requested = this.recordPosition();
      const request = ++this.recordRequest;
      const filters = this.libraryFilters();
      const sort = this.librarySort;
      const sameScope = this.appliedKind === this.kind && compare(this.appliedFilter, filters);
      if (!sameScope || address === "push") this.cancelConfirmation();
      if (!sameScope) this.clearSelection();
      this.recordsLoading = true;
      this.pageJump = null;
      try {
        const result = await api("records/" + this.kind + "?" + new URLSearchParams({
          ...filters, sort, limit: this.listSize, offset: this.offset,
        }));
        if (request === this.recordRequest && requested === this.recordPosition()) {
          if (!result.items.length && this.offset > 0) {
            this.offset = Math.max(0, Math.floor((result.total - 1) / this.listSize) * this.listSize);
            await this.loadRecords(address);
            return;
          }
          if (this.selectAllMatches && result.total !== this.records.total) this.cancelConfirmation();
          const current = new Map(result.items.map(row => [row.id, row]));
          this.selectedRecords = this.selectedRecords.filter(item => {
            const row = current.get(item.id);
            return !row || (row.created_at === item.created_at && row.updated_at === item.updated_at);
          });
          this.records = result;
          this.appliedFilter = filters;
          this.appliedKind = this.kind;
          this.appliedSort = sort;
          if (this.page === "library") this.setAddress(this.libraryAddress(), address === "replace");
        }
      } catch (err) {
        if (this.page === "library" && request === this.recordRequest && requested === this.recordPosition()) {
          this.appliedKind = "";
          this.error = err.message;
        }
      } finally {
        if (request === this.recordRequest) this.recordsLoading = false;
      }
    },
    recordSelected(id) {
      const record = this.records.items.find(item => item.id === id);
      return this.selectAllMatches || !!record && this.selectedRecords.some(item => item.id === id &&
        item.created_at === record.created_at && item.updated_at === record.updated_at);
    },
    selectRecord(id, checked) {
      const selected = this.selectedRecords.filter(value => value.id !== id);
      const target = this.records.items.find(item => item.id === id);
      if (checked && target) {
        const { created_at, updated_at } = target;
        selected.push({ id, created_at, updated_at });
      }
      this.selectedRecords = selected;
    },
    toggleSelection() {
      const checked = !this.selectedPage;
      for (const { id } of this.records.items) this.selectRecord(id, checked);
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
      if (this.kind !== "papers" || this.paperTaskActive || this.paperTaskBusy) return;
      const intent = this.captureBulkIntent("extract");
      if (!intent) return;
      const scope = intent.filtered ? "执行时符合当前筛选条件的全部论文" :
        `选中的 ${this.recordCount(intent.count, intent.kind)}论文`;
      if (!await this.askConfirm("提取核心问题",
        `将处理${scope}，覆盖已有核心问题（含人工保护值），没有技术摘要的论文会自动跳过。`,
        "开始提取", "取消", intent.token)) return;
      if (intent.token !== this.confirmationToken || intent.hash !== location.hash || this.paperTaskBusy || this.paperTaskActive) return;
      this.paperTaskBusy = true;
      try {
        const task = await api("enrich/papers/jobs", "POST", intent.scope);
        if (intent.token === this.confirmationToken) this.clearSelection();
        await this.updatePaperTask(task);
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
      if (this.reviewingBulk) return;
      const intent = this.captureBulkIntent(target);
      if (!intent) return;
      const label = { papers: "论文", faculty: "师资记录" }[intent.kind] || this.schema[intent.kind].label + "记录";
      const scope = intent.filtered ? `执行时符合当前筛选条件的全部${label}` :
        `选中的 ${this.recordCount(intent.count, intent.kind)}${label}`;
      if (!await this.askConfirm("批量审核",
        `将${scope}设为「${this.statusName(intent.action)}」。`,
        "确认更新", "取消", intent.token)) return;
      if (intent.token !== this.confirmationToken || intent.hash !== location.hash || this.reviewingBulk) return;
      this.reviewingBulk = true;
      try {
        const result = await api("records/" + intent.kind + "/batch-review", "POST", { ...intent.scope, target: intent.action });
        if (intent.token === this.confirmationToken) {
          this.clearSelection();
          await this.loadRecords();
        }
        this.showNotice(`已更新 ${this.recordCount(result.updated, intent.kind)}`);
      } catch (err) { this.error = err.message; }
      finally { this.reviewingBulk = false; }
    },
    captureBulkIntent(action) {
      if (this.confirmation || !this.selectionCurrent || !this.selectionCount) return null;
      const filtered = this.selectAllMatches;
      const scope = filtered ? { ...this.appliedFilter, filtered: true } : { targets: this.selectedRecords };
      if (!filtered) {
        for (const key of ["unit_id", "year_from", "year_to", "link_review"]) {
          if (this.appliedFilter[key] != null) scope[key] = this.appliedFilter[key];
        }
      }
      return freezeSnapshot(clone({
        kind: this.kind, action, count: this.selectionCount, filtered, scope,
        hash: location.hash, token: ++this.confirmationToken,
      }));
    },
    async quickReview(record, review) {
      const kind = this.kind;
      try {
        await api("records/" + this.kind + "/" + record.id, "PATCH", { review_status: review, expected_updated_at: record.updated_at });
        if (this.kind !== kind || this.page !== "library") return;
        this.selectRecord(record.id, false);
        await this.loadRecords();
        this.showNotice("审核状态已更新");
      } catch (err) { this.error = err.message; }
    },
    async openTombstones() {
      if (this.tombstoneBusy) return;
      const kind = this.kind;
      this.tombstoneRows = [];
      this.tombstoneBusy = true;
      try {
        await this.showDialog("tombstones", "禁止重新采集的记录");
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
        this.showNotice("已允许重新采集");
      } catch (err) {
        if (this.modal === "tombstones") this.modalError = err.message;
      } finally { this.tombstoneBusy = false; }
    },
  },
};
