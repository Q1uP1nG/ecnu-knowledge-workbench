import { api } from "../api.js";
import { recordColumns } from "../columns.js?v=patent-application-number";
import { blankList } from "./shared.js?v=workbench-modules";

export default {
  data() {
    return {
      units: [], selectedUnit: null, collapsed: {}, unitPickerOpen: true,
      unitTypes: ["学部", "书院", "学院", "系", "研究机构", "直属单位", "学校"],
      unitKind: "faculty", unitOffset: 0, unitRecords: blankList(), unitCounts: null,
      unitRecordsRequest: 0, unitCountsRequest: 0, pageSize: 20, unitQuery: "",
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
    directoryHint() {
      const unit = this.activeUnit;
      if (!unit?.directory_hint || this.unitEligibility.get(unit.id)) return undefined;
      return this.units.find(target => target.id === unit.directory_hint);
    },
    unitCollectionLabel() {
      const unit = this.activeUnit;
      if (!unit) return "";
      if (unit.research_platform) return "学者来自关联成果";
      if (!unit.enabled) return "已暂停采集";
      if (this.unitEligibility.get(unit.id)) return "可独立采集";
      if (this.directoryHint) return `师资由 ${this.directoryHint.name} 采集`;
      return "未配置独立教师目录";
    },
    missingUnitDirectory() {
      return Boolean(this.activeUnit?.enabled && !this.activeUnit.research_platform &&
        !this.directoryHint && !this.unitEligibility.get(this.activeUnit.id));
    },
    unitRecordRows() {
      return this.unitRecords.items.map(record => ({
        record,
        secondary: recordColumns(this.unitKind, record, this.unitName)
          .filter(column => column.label !== "主归属院系" && String(column.value).trim()),
      }));
    },
    tree() { return this.unitTreeRows(this.collapsed); },
    unitOptions() { return this.unitTreeRows(); },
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
      return this.unitOptions.filter(unit => keep.has(unit.id));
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
    unitCurrentPage() { return Math.floor(this.unitOffset / this.pageSize) + 1; },
    unitTotalPages() { return Math.max(1, Math.ceil((this.unitRecords.total || 0) / this.pageSize)); },
  },
  methods: {
    async loadUnits() {
      try {
        this.units = await api("units");
        if (!this.activeUnit) {
          this.selectedUnit = this.units[0]?.id ?? null;
          this.unitCounts = null;
          this.unitOffset = 0;
        }
        await this.loadUnitAssets();
      } catch (err) { if (this.page === "units") this.error = err.message; }
    },
    unitTreeRows(collapsed = {}) {
      const groups = new Map(), rows = [];
      for (const unit of this.units) {
        if (!groups.has(unit.parent_id)) groups.set(unit.parent_id, []);
        groups.get(unit.parent_id).push(unit);
      }
      const visit = (parent, depth) => {
        for (const unit of groups.get(parent) || []) {
          rows.push({ ...unit, depth, hasChildren: groups.has(unit.id) });
          if (!collapsed[unit.id]) visit(unit.id, depth + 1);
        }
      };
      visit(null, 0);
      return rows;
    },
    coordinateUnit() { return [this.selectedUnit, this.unitKind, this.unitOffset].join(":"); },
    unitName(id) { return this.units.find(unit => unit.id === id)?.name || ""; },
    async loadUnitAssets() {
      await Promise.all([this.loadUnitRecords(), this.loadUnitCounts()]);
    },
    async loadUnitCounts() {
      const unitId = this.activeUnit?.id;
      if (unitId == null) { this.unitCounts = null; return; }
      const request = ++this.unitCountsRequest;
      const isCurrent = () => this.page === "units" && this.selectedUnit === unitId && request === this.unitCountsRequest;
      try {
        const result = await api(`units/${unitId}/counts`);
        if (isCurrent()) this.unitCounts = result;
      } catch (err) { if (isCurrent()) this.error = err.message; }
    },
    async loadUnitRecords() {
      if (!this.activeUnit) { this.unitRecords = blankList(); return; }
      const position = this.coordinateUnit();
      const request = ++this.unitRecordsRequest;
      const isCurrent = () => this.page === "units" && request === this.unitRecordsRequest && position === this.coordinateUnit();
      try {
        const result = await api("records/" + this.unitKind + "?" + new URLSearchParams({
          unit_id: this.selectedUnit, limit: this.pageSize, offset: this.unitOffset,
        }));
        if (isCurrent()) {
          if (!result.items.length && this.unitOffset > 0) {
            this.unitOffset = Math.max(0, Math.floor((result.total - 1) / this.pageSize) * this.pageSize);
            await this.loadUnitRecords();
            return;
          }
          this.unitRecords = result;
        }
      } catch (err) { if (isCurrent()) this.error = err.message; }
    },
    selectUnit(id) {
      this.selectedUnit = id; this.unitOffset = 0; this.unitRecords = blankList(); this.unitCounts = null;
      this.unitPickerOpen = false; return this.loadUnitAssets();
    },
    openUnitLibrary() {
      if (this.activeUnit) return this.navigate("library", { kind: this.unitKind, unit_id: this.activeUnit.id });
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
    async ensureUnits(token = this.recordSession) {
      if (this.units.length) return;
      try {
        const units = await api("units");
        if (!this.units.length) this.units = units;
      } catch (err) { if (token === this.recordSession) this.error = err.message; }
    },
    async toggleUnit() {
      try {
        const unit = this.activeUnit;
        await api("units/" + unit.id, "PATCH", { enabled: !unit.enabled });
        await this.loadUnits();
      } catch (err) { this.error = err.message; }
    },
    openUnit(unit, parent = null) {
      this.editingId = unit?.id || null;
      this.draft = unit ? { name: unit.name, type: unit.type, enabled: unit.enabled, parent_id: unit.parent_id,
        website_url: unit.website_url, faculty_url: unit.faculty_url } :
        { name: "", type: "学院", enabled: true, parent_id: parent, website_url: "", faculty_url: "" };
      this.showDialog("unit", unit ? "编辑院系" : "新增院系");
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
  },
};
