import { api, jsonResponse } from "../api.js";
import { readOnlyValue } from "../columns.js?v=patent-application-number";
import { clone, compare } from "./shared.js?v=workbench-modules";

const patentIdentifierNames = ["专利号", "申请号", "申请日", "公开/公告号", "公开/公告日"];
const publicationStages = { application_publication: "申请公布", grant_announcement: "授权公告", publication: "公开" };

export default {
  data() {
    return {
      drawerStack: [], recordMode: "read", drawerOrigin: null, reviewCursor: null, recordSession: 0,
      pickerQuery: "", editKind: "", original: null, originals: [], uploading: false, dragOriginal: false,
      allowRecrawl: false, patentPublicationsError: "",
    };
  },
  computed: {
    detailFields() {
      const priority = { faculty: ["所属学院/系", "职称", "研究方向关键词", "研究方向详述", "代表性成果"],
        papers: ["解决的核心问题", "技术摘要", "作者", "第一作者", "发表年份"] }[this.editKind] || [];
      const spec = this.schema[this.editKind];
      if (!spec || !this.original) return [];
      const fields = this.readFields(spec.fields.filter(field => field.name !== spec.title &&
        (this.editKind !== "patents" || !patentIdentifierNames.includes(field.name))), this.original.values);
      const rank = name => priority.includes(name) ? priority.indexOf(name) : priority.length;
      return fields.sort((a, b) => rank(a.name) - rank(b.name));
    },
    patentIdentifiers() {
      if (this.editKind !== "patents" || !this.original) return [];
      return patentIdentifierNames.map(name => ({ name, text: this.original.values[name] }));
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
    filteredPickerUnits() {
      const needle = this.pickerQuery.trim().toLowerCase();
      if (!needle) return this.units;
      const picked = new Set(this.draft.org_unit_ids || []);
      return this.units.filter(u => picked.has(u.id) || u.name.toLowerCase().includes(needle));
    },
  },
  methods: {
    publicationStage(stage) { return publicationStages[stage] || publicationStages.publication; },
    readFields(fields, values) {
      return fields.map(field => {
        const paperFocus = this.editKind === "papers" && ["解决的核心问题", "技术摘要"].includes(field.name);
        const facultyKeywords = this.editKind === "faculty" && field.name === "研究方向关键词";
        return { ...field, ...readOnlyValue(field.name, values[field.name]), wide: field.long || paperFocus || facultyKeywords, paperFocus };
      }).filter(field => field.paperFocus || field.text != null && String(field.text).trim());
    },
    originalStatus(status) { return { downloaded: "已归档", manual: "人工上传", link_only: "仅链接", failed: "获取失败" }[status]; },
    isFieldLocked(name) { return Boolean(this.original?.locked_fields?.includes(name)); },
    lockedFieldCount(item) { return (item.locked_fields || []).filter(k => !k.startsWith("@")).length; },
    recordDirty() {
      return this.modal === "record" && this.recordMode === "edit" && !compare(this.draft, this.initialDraft);
    },
    async canLeaveDialog() {
      if (this.uploading || this.saving) return false;
      return !this.recordDirty() || await this.askConfirm("放弃未保存的修改？",
        "离开后这次修改将被丢弃。", "放弃修改", "继续编辑");
    },
    async requestClose() {
      const token = this.recordSession;
      const canLeave = await this.canLeaveDialog();
      if (!canLeave || token !== this.recordSession) return;
      if (this.modal === "record") this.closeRecordSession();
      else this.$refs.dialog.close();
    },
    closeRecordSession() {
      if (this.modal !== "record") {
        this.recordSession++;
        return;
      }
      this.$refs.dialog.close();
      this.closeDialog();
    },
    closeDialog() {
      if (this.$refs.dialog.open || !this.modal) return;
      const token = ++this.recordSession;
      const origin = this.drawerOrigin;
      if (this.modal === "record") {
        this.cancelConfirmation();
        this.saving = false; this.uploading = false;
      }
      this.modal = ""; this.modalError = ""; this.editingId = null;
      this.drawerStack = []; this.drawerOrigin = null; this.reviewCursor = null;
      if (origin) this.$nextTick(() => {
        if (token !== this.recordSession) return;
        if (origin.isConnected && ["library", "units"].includes(this.page)) origin.focus();
        else if (this.page === "library") document.getElementById("query")?.focus({ preventScroll: true });
      });
    },
    async openRecord(record, kind = this.kind, mode = "read", fromList = false, token = ++this.recordSession) {
      if (token !== this.recordSession) return;
      await this.showRecord(record, kind, mode, token, {
        drawerOrigin: document.activeElement, drawerStack: [],
        reviewCursor: fromList ? { kind, filters: { ...this.appliedFilter }, sort: this.appliedSort } : null,
      });
    },
    async showRecord(record, kind, mode = "read", token = ++this.recordSession, drawerState) {
      if (token !== this.recordSession) return;
      const newUnit = !record && this.page === "units" && this.researchKinds.includes(kind) ? this.activeUnit?.id : null;
      if (this.researchKinds.includes(kind)) {
        await this.ensureUnits(token);
        if (token !== this.recordSession) return;
      }
      if (drawerState) Object.assign(this, drawerState);
      this.recordMode = record ? mode : "edit";
      this.editKind = kind;
      this.editingId = record?.id || null;
      this.original = record ? clone(record) : null;
      this.patentPublicationsError = "";
      this.originals = [];
      this.related = {};
      this.relatedExcluded = {};
      this.relationReasons = {};
      this.relationSession = token;
      this.relationSearch = {};
      this.relationEdits = {};
      this.allowRecrawl = false;
      this.pickerQuery = "";
      const values = record ? clone(record.values) : {};
      if (kind === "policies") {
        for (const field of ["申报状态", "待确认原因", "关键字段提取依据", "政策核对提示"]) delete values[field];
      }
      for (const section of this.schema[kind].sections) values[section.name] ||= [];
      this.draft = { values, review_status: record?.review_status || "pending", org_unit_id: record?.org_unit_id ?? newUnit ?? null,
                     source_url: record?.source_url || "" };
      if (kind === "papers") {
        this.draft.org_unit_ids = clone(record?.org_unit_ids || (newUnit != null ? [newUnit] : []));
        delete this.draft.org_unit_id;
      }
      this.initialDraft = clone(this.draft);
      await this.showDialog("record", record?.values[this.schema[kind].title] || "新增" + this.schema[kind].label, token);
      if (token !== this.recordSession) return;
      this.$refs.dialog.querySelector(".dialog-body")?.scrollTo(0, 0);
      this.$refs.dialog.querySelector("h2")?.focus({ preventScroll: true });
      if (record) {
        const original = this.original;
        const publications = kind === "patents" && mode === "read" && !Array.isArray(original.publications)
          ? this.loadPatentPublications(original, token) : null;
        const targets = { faculty: ["papers", "patents"], papers: ["faculty"], patents: ["faculty"] };
        for (const target of targets[kind] || []) {
          this.loadRelated(target, 0, token);
          this.loadExcluded(target, 0, token);
        }
        try {
          const files = await api("records/" + kind + "/" + record.id + "/attachments");
          if (token !== this.recordSession || this.original !== original) return;
          this.originals = files;
        } catch (err) { if (token === this.recordSession && this.original === original) this.modalError = err.message; }
        finally { await publications; }
      }
    },
    async loadPatentPublications(record, token) {
      const isCurrent = () => token === this.recordSession && this.original === record;
      try {
        const detail = await api(`records/patents/${record.id}`);
        if (isCurrent()) record.publications = detail.publications || [];
      } catch (err) {
        if (isCurrent()) this.patentPublicationsError = err.message;
      }
    },
    recordRequestFailed(token, err) {
      if (token !== this.recordSession) return;
      this.modalError = err.message;
      if (this.modal === "record" && this.relationSession !== token) {
        this.relationSession = token;
        this.relationEdits = {};
        this.relationReasons = {};
        for (const target of Object.keys(this.related)) {
          this.loadRelated(target, this.related[target].offset, token);
          this.loadExcluded(target, this.relatedExcluded[target]?.offset, token);
          if (this.relationSearch[target]) this.searchRelations(target);
        }
      }
    },
    async openRelated(relatedKind, row) {
      const current = this.recordSession;
      const canLeave = await this.canLeaveDialog();
      if (!canLeave || current !== this.recordSession) return;
      const token = ++this.recordSession;
      const drawerStack = [...this.drawerStack, { kind: this.editKind, id: this.editingId,
        title: this.modalTitle, scroll: this.$refs.dialog.querySelector(".dialog-body")?.scrollTop }];
      try {
        const record = await api(`records/${relatedKind}/${row.id}`);
        if (token !== this.recordSession) return;
        await this.showRecord(record, relatedKind, "read", token, { drawerStack });
      } catch (err) { this.recordRequestFailed(token, err); }
    },
    async backInDrawer() {
      const current = this.recordSession;
      const canLeave = await this.canLeaveDialog();
      if (!canLeave || current !== this.recordSession) return;
      const entry = this.drawerStack.at(-1);
      if (!entry) return;
      const token = ++this.recordSession;
      const drawerStack = this.drawerStack.slice(0, -1);
      try {
        const record = await api(`records/${entry.kind}/${entry.id}`);
        if (token !== this.recordSession) return;
        await this.showRecord(record, entry.kind, "read", token, { drawerStack });
        if (token !== this.recordSession) return;
        this.$refs.dialog.querySelector(".dialog-body")?.scrollTo(0, entry.scroll || 0);
      } catch (err) { this.recordRequestFailed(token, err); }
    },
    async reviewNext(decision) {
      if (this.saving || !this.reviewCursor || this.drawerStack.length || this.original?.review_status !== "pending") return;
      const token = ++this.recordSession;
      this.saving = true;
      this.modalError = "";
      try {
        const { kind, filters, sort = "updated_desc" } = this.reviewCursor;
        const current = this.original;
        const result = await api(`records/${kind}?` + new URLSearchParams({
          ...filters, sort, review: "pending", after_id: current.id, limit: 1,
        }));
        if (token !== this.recordSession) return;
        if (decision !== null) {
          await api(`records/${kind}/${current.id}`, "PATCH", {
            review_status: decision, expected_updated_at: current.updated_at,
          });
          if (this.appliedKind === kind) this.selectRecord(current.id, false);
          if (token !== this.recordSession) return;
          await this.loadRecords();
          if (token !== this.recordSession) return;
        }
        if (result.items.length) {
          await this.showRecord(result.items[0], kind, "read", token);
          if (token !== this.recordSession) return;
        } else {
          this.closeRecordSession();
          this.showNotice(decision ? `${this.statusName(decision)}，后面没有待审核记录` : "后面没有待审核记录");
        }
      } catch (err) { this.recordRequestFailed(token, err); }
      finally { if (token === this.recordSession) this.saving = false; }
    },
    async editPaperSample(sample) {
      const token = ++this.recordSession;
      try {
        const record = await api("records/papers/" + sample.id);
        if (token !== this.recordSession) return;
        await this.openRecord(record, "papers", "edit", false, token);
      } catch (err) { if (token === this.recordSession) this.error = err.message; }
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
      if (this.modal !== "record" || !this.editingId || !files.length || this.uploading || this.saving) return;
      const token = this.recordSession;
      const { editKind, editingId } = this;
      const isCurrent = () => token === this.recordSession && this.editKind === editKind && this.editingId === editingId;
      this.uploading = true;
      this.modalError = "";
      try {
        let duplicates = 0;
        for (const file of files) {
          const form = new FormData();
          form.append("file", file);
          form.append("expected_updated_at", this.original.updated_at);
          const response = await fetch(`/api/records/${editKind}/${editingId}/attachments`, { method: "POST", body: form });
          if (!isCurrent()) return;
          const result = await jsonResponse(response, "上传失败");
          if (!isCurrent()) return;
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
            if (kind === editKind) {
              const index = list.items.findIndex(item => item.id === result.record.id);
              if (index !== -1) list.items[index] = { ...list.items[index], ...result.record };
            }
          }
        }
        this.showNotice(duplicates
          ? `保存 ${files.length - duplicates} 份原件，${duplicates} 份内容相同，已跳过。`
          : "原件已保存");
      } catch (err) { if (isCurrent()) this.modalError = err.message; }
      finally {
        if (token === this.recordSession) this.uploading = false;
        if (event.target instanceof HTMLInputElement) event.target.value = "";
      }
    },
    async removeRecord() {
      const token = this.recordSession;
      const { editKind, editingId, original } = this;
      const isCurrent = () => token === this.recordSession && this.original === original;
      const blockRecrawl = !this.allowRecrawl;
      const detail = blockRecrawl ? "后续采集将跳过这条记录。" : "后续采集可重新入库。";
      if (this.saving || this.uploading || !await this.askConfirm("删除条目", "将删除记录及其原件引用。" + detail, "删除")) return;
      if (!isCurrent()) return;
      this.saving = true;
      try {
        await api(`records/${editKind}/${editingId}?` + new URLSearchParams({
          expected_updated_at: original.updated_at,
          block_recrawl: String(blockRecrawl),
        }), "DELETE");
        if (this.appliedKind === editKind) this.selectRecord(editingId, false);
        if (!isCurrent()) return;
        this.closeRecordSession();
        if (this.page === "units") await this.loadUnitAssets();
        if (this.page === "library") await this.loadRecords();
        this.showNotice("记录已删除");
      } catch (err) { if (isCurrent()) this.modalError = err.message; }
      finally { if (token === this.recordSession) this.saving = false; }
    },
  },
};
