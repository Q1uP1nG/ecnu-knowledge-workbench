import { api, downloadFile, jsonResponse } from "../api.js?v=zip-timeout";

export default {
  data() {
    return {
      excelKind: "research", exportKind: "services", exportReview: "", exportScope: "all", includeOriginals: true,
      exchangeTab: "import", exportFormat: "xlsx", downloading: {}, strictExport: false, zipSeconds: null,
      importFile: null, importReview: "pending", overwriteReview: false, importResult: null, importBusy: false, importError: "",
      importPolicy: { can_preview: false, can_write: false }, dragImport: false,
    };
  },
  methods: {
    chooseImportFile(file) {
      this.dragImport = false;
      if (this.importBusy) return;
      this.importResult = null;
      this.importError = file && !/\.xlsx$/i.test(file.name) ? "请选择 .xlsx 工作簿" : "";
      this.importFile = this.importError ? null : file;
    },
    async submitImport(dryRun) {
      if (!this.importFile || this.importBusy || !this.importPolicy.can_preview ||
          (!dryRun && (!this.importPolicy.can_write || !this.importResult?.plan))) return;
      const plan = this.importResult?.plan;
      this.importBusy = true;
      this.importError = "";
      this.importResult = null;
      try {
        const body = new FormData();
        body.append("file", this.importFile);
        body.append("dry_run", String(dryRun));
        body.append("review_status", this.importReview);
        body.append("overwrite_review", String(this.overwriteReview));
        if (!dryRun) body.append("expected_plan", plan);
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
      let timer;
      try {
        const filters = currentList ? { ...this.appliedFilter, kind: this.kind } : { review: this.exportReview };
        if (path === "xlsx" && !currentList) filters.kind = this.excelKind;
        if (path === "bundle") {
          filters.scope = this.exportScope;
          filters.include_originals = String(this.includeOriginals);
          const start = Date.now();
          this.zipSeconds = 0;
          timer = setInterval(() => { this.zipSeconds = Math.floor((Date.now() - start) / 1000); }, 1000);
        }
        if (path === "xlsx" || path === "bundle") {
          if (!currentList && this.strictExport) filters.strict = "true";
        }
        const truncated = await downloadFile("export/" + path, filters);
        if (truncated) {
          const kind = filters.kind || "all";
          const count = this.recordCount(truncated, kind) + (kind === "papers" ? "论文" : "记录");
          this.showNotice(path === "bundle"
            ? `${count}的 Excel 文本已截断，包内有完整 JSONL。`
            : `${count}含超长文本，完整内容可从 JSONL 或 ZIP 取得。`);
        } else if (path === "bundle") {
          this.showNotice("ZIP 已生成，已请求浏览器下载。可在下载列表中查看进度。");
        }
      } catch (err) {
        this.error = path === "bundle" && err.name === "TimeoutError"
          ? "ZIP 生成超时，请缩小导出范围，或取消包含归档原件与附件后重试。" : err.message;
      } finally {
        if (path === "bundle") {
          clearInterval(timer);
          this.zipSeconds = null;
        }
        this.downloading[key] = false;
      }
    },
    async downloadTemplate() {
      if (this.downloading.template) return;
      this.downloading.template = true;
      try { await downloadFile("import/template"); }
      catch (err) { this.error = err.message; }
      finally { this.downloading.template = false; }
    },
  },
};
