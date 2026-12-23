import { api } from "../api.js";
import { cronLabel, readCron, weekdays, writeCron } from "../cron.js";
import { clone, compare } from "./shared.js?v=workbench-modules";

const sourceLabels = {
  ecnu_crossref: "华东师大论文 · Crossref 摘要补全",
  ecnu_ops_patents: "华东师大专利 · EPO OPS（待查队列）",
  ecnu_patent_pool: "华东师大专利 · 合并线索与公告清单",
  ecnu_library_patents: "华东师大图书馆 · 专利简报（待查队列）",
  ecnu_verified_patents: "华东师大专利 · 公开文献核验",
  ecnu_faculty: "华东师大师资与院系",
  ecnu_openalex_papers: "华东师大论文 · OpenAlex",
  ecnu_science_park: "华东师大国家大学科技园",
  ecnu_kjc_transfer: "华东师大科技处 · 专利与成果转化",
  shanghai_policies: "扶持政策 · 科技园与上海市",
  ecnu_lens_patents: "华东师大专利 · Lens",
  ecnu_lens_scholar: "华东师大论文 · Lens",
};
const openAlexStrategy = options => options.from_updated_date ? "updated" : options.sync_strategy || "publication";

export default {
  data() {
    return {
      sources: [], sourcesReady: false, sourceTab: "plan", sourceDrafts: {}, sourceSaving: {}, sourceErrors: {},
      expandedSource: null,
      wechatLinks: "", showWechatImport: false,
      sourceRevision: 0, sourceRunFilter: "", runs: [], activeRun: null, runInfo: null, runLogs: [], polling: false,
      runLogLevel: "", runLogHasOlder: false, runLogHistory: false, runLogLoading: false, runLogRequest: 0,
      startingSources: [], weekdays,
      researchRefresh: {}, retryingResearch: false, sourceDefaults: {}, sourceOverrides: {}, sourceInitialOptions: {},
      sourceSchedule: null, sourceLimitModes: {},
      optionLabels: {
        max_units: "院系数量上限", max_teachers_per_unit: "每院系人数上限", max_papers: "论文数量上限",
        publication_year: "发表年份", sync_strategy: "论文增量策略", from_updated_date: "更新日期起点",
        max_news_pages: "新闻列表页数上限", max_news_items: "新闻篇数上限",
        skip_recent_days: "跳过近期已采天数", max_patents: "专利数量上限",
        max_notices: "公示数量上限", max_policies: "政策数量上限", from_date: "公开日期起点",
        sort_order: "公开日期排序", download_attachments: "自动获取原件",
      },
      sourceOptionUnits: {
        max_units: "个", max_teachers_per_unit: "人", max_papers: "篇", max_news_pages: "页",
        max_news_items: "篇", max_patents: "条", max_notices: "条", max_policies: "条",
      },
    };
  },
  computed: {
    sourceSchedulePreview() {
      if (!this.draft.enabled) return "未开启定时";
      if (!this.draft.cron.trim()) return this.sourceSchedule.frequency === "custom" ? "请输入 Cron 表达式" : "请选择运行时间";
      const label = cronLabel(this.draft.cron);
      return (label === "自定义" ? "自定义表达式" : label) + " · 北京时间";
    },
    visibleRuns() { return this.sourceRunFilter === "running" ? this.runs.filter(run =>
      run.status === "running" || run.id === this.activeRun) : this.runs; },
    anyRunning() {
      return this.startingSources.length > 0 ||
        this.sources.some(source => source.running) ||
        (!this.sourcesReady && (this.dashboard.recent || []).some(run => run.status === "running"));
    },
  },
  methods: {
    sourceName(key) { return this.sources.find(source => source.id === key)?.label ||
      this.dashboard.source_labels?.[key] || sourceLabels[key] || "历史采集来源"; },
    cronLabel,
    readSimpleSchedule(source) { return readCron(source.cron); },
    cleanBatch(source) {
      return Boolean(source.last_batch_at && source.latest_run?.finished_at === source.last_batch_at);
    },
    sourceSync(source) {
      if (source.latest_run?.status === "failed") return "最近采集失败，请查看日志";
      if (source.latest_run?.status === "partial") return "最近一次仅部分完成，请查看日志";
      if (source.id === "ecnu_crossref" && source.cursor_json?.doi) return "已保存 DOI 进度，下一批继续";
      if (source.id === "ecnu_openalex_papers" && this.paperWindow(source)) {
        return this.cleanBatch(source) ? "本批已完成，整轮尚未结束" : "整轮尚未结束";
      }
      return source.last_synced_at ? "完整同步 " + this.formatTime(source.last_synced_at) : "尚无完整同步记录";
    },
    paperWindow(source) {
      const options = source.options || {};
      const strategy = openAlexStrategy(options);
      const year = options.publication_year ?? null, order = options.sort_order || "desc";
      const windows = Object.entries(source.cursor_json || {}).filter(([, data]) => data.inflight)
        .map(([key, data]) => ({ strategy: key.split(":")[0], ...data.inflight }))
        .filter(item => item.order === order && item.signature?.[1] === year)
        .sort((a, b) => String(b.saved_at || "").localeCompare(String(a.saved_at || "")));
      return windows.find(item => item.strategy === strategy &&
        (strategy !== "updated" || item.signature[2] === (options.from_updated_date || null))) ||
        (strategy === "updated" ? windows.find(item => item.strategy === "publication") : undefined);
    },
    runStatus(run) {
      const status = run.status === "running" && run.cancel_requested_at ? "cancelling" : run.status;
      if (status === "partial") {
        return run.failed > 0
          ? { label: "部分记录失败，查看日志", tone: "partial" }
          : { label: "本批完成", tone: "succeeded" };
      }
      return { label: this.statusName(status), tone: status };
    },
    logLevel(key) { return { info: "信息", warning: "提示", error: "错误" }[key] || key; },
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
            .map(run => [run.id, run])).values()].sort((a, b) => b.id - a.id) : runs;
        this.researchRefresh = refresh;
        if (this.page === "sources" && this.sourceTab === "runs") {
          if (this.activeRun && this.runLogHistory) {
            this.runInfo = runs.find(run => run.id === this.activeRun) || this.runInfo;
          } else if (this.activeRun) await this.loadLogs(this.activeRun);
          else await this.selectLatestRun();
        }
      } catch (err) { if (this.page === "sources") this.error = err.message; }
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
    async loadLogs(id, { latest = false, before = null } = {}) {
      if (id !== this.activeRun || (!latest && before === null && (this.runLogLoading || this.runLogHistory))) return;
      const request = ++this.runLogRequest;
      const cursor = this.runLogs.at(-1)?.id || 0;
      const replace = latest || before !== null || !cursor;
      const query = new URLSearchParams(before !== null ? { before } : replace ? { latest: true } : { after: cursor });
      if (this.runLogLevel) query.set("level", this.runLogLevel);
      const isCurrent = () => id === this.activeRun && request === this.runLogRequest;
      this.runLogLoading = true;
      try {
        const result = await api("runs/" + id + "/logs?" + query);
        if (!isCurrent()) return;
        this.runInfo = result.run;
        if (replace) {
          this.runLogs = result.logs;
          this.runLogHasOlder = result.has_older;
          this.runLogHistory = before !== null;
        } else {
          const combined = [...this.runLogs, ...result.logs];
          this.runLogHasOlder ||= combined.length > 500;
          this.runLogs = combined.slice(-500);
        }
      } catch (err) {
        if (isCurrent()) this.error = err.message;
      } finally {
        if (isCurrent()) this.runLogLoading = false;
      }
    },
    async loadOlderLogs() {
      if (this.runLogHasOlder && !this.runLogLoading && this.runLogs.length) {
        await this.loadLogs(this.activeRun, { before: this.runLogs[0].id });
      }
    },
    async setRunLogLevel(level) {
      this.runLogLevel = level;
      this.runLogs = [];
      this.runLogHasOlder = false;
      this.runLogHistory = false;
      await this.loadLogs(this.activeRun, { latest: true });
    },
    async selectRun(id) {
      this.activeRun = id;
      this.runInfo = null;
      await this.setRunLogLevel("");
    },
    async selectLatestRun() {
      if (this.page !== "sources" || this.sourceTab !== "runs" || this.activeRun) return;
      const latest = this.visibleRuns[0];
      if (latest) await this.selectRun(latest.id);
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
    async importWechatLinks() {
      if (this.wechatLinks.trim()) {
        await this.startRun("shanghai_policies", "incremental", false, [], false, this.wechatLinks);
      }
    },
    async startRun(id, mode = "incremental", unlimited = false, unitIDs = [], replay = false, wechatLinks = null, policyPages = null) {
      if (this.isRunning(id)) return;
      this.startingSources.push(id);
      try {
        const options = wechatLinks === null ? { mode, unlimited, unit_ids: unitIDs, replay_cache: replay } : { wechat_links: wechatLinks };
        if (id === "shanghai_policies" && mode === "full" && policyPages != null && policyPages !== "") {
          options.policy_page_limit = policyPages;
        }
        const result = await api("sources/" + id + "/run", "POST", options);
        if (wechatLinks !== null) {
          this.wechatLinks = "";
          this.showWechatImport = false;
        }
        if (this.modal) this.$refs.dialog.close();
        await this.openRun(result.id);
        this.showNotice(wechatLinks === null ? "采集任务已启动" : "微信文章导入任务已启动");
      } catch (err) {
        if (this.modal) this.modalError = err.message;
        else this.error = err.message;
      }
      finally { this.startingSources = this.startingSources.filter(key => key !== id); }
    },
    openSource(source) {
      this.editingId = source.id;
      this.sourceDefaults = clone(source.default_options || {});
      this.sourceOverrides = clone(source.option_overrides || {});
      this.sourceInitialOptions = clone(source.options);
      this.draft = clone({ enabled: source.enabled, cron: source.cron, options: source.options });
      this.normalizeSourceStrategy();
      const schedule = readCron(source.cron);
      this.sourceSchedule = schedule
        ? { ...schedule, customCron: null }
        : { frequency: "custom", weekday: 1, time: "04:00", customCron: source.cron };
      this.resetSourceLimitModes();
      this.showDialog("source", source.label + " · 采集配置");
    },
    setSourceScheduleMode(frequency) {
      const schedule = this.sourceSchedule;
      if (schedule.frequency === frequency) return;
      if (schedule.frequency === "custom") {
        const parsed = readCron(this.draft.cron);
        if (parsed) {
          schedule.time = parsed.time;
          if (parsed.frequency === "weekly") schedule.weekday = parsed.weekday;
        }
      }
      schedule.frequency = frequency;
      if (frequency === "custom") this.updateCustomCron(schedule.customCron ?? this.draft.cron);
      else this.syncSourceCron();
    },
    setSourceWeekday(day) {
      this.sourceSchedule.weekday = day;
      this.syncSourceCron();
    },
    setSourceTime(value) {
      this.sourceSchedule.time = value;
      this.syncSourceCron();
    },
    syncSourceCron() {
      this.draft.cron = this.sourceSchedule.time ? writeCron(this.sourceSchedule) : "";
    },
    updateCustomCron(value) {
      this.sourceSchedule.customCron = value;
      this.draft.cron = value;
    },
    resetSourceLimitModes() {
      this.sourceLimitModes = Object.fromEntries(Object.entries(this.draft.options)
        .filter(([key]) => key.startsWith("max_")).map(([key, value]) => [key, value > 0]));
    },
    isSourceLimited(key) { return this.sourceLimitModes[key]; },
    setSourceLimit(key, limited) {
      if (limited === this.isSourceLimited(key)) return;
      this.sourceLimitModes[key] = limited;
      this.draft.options[key] = limited ? "" : 0;
      if (limited) this.$nextTick(() => document.getElementById("source-option-" + key)?.focus());
    },
    restoreSourceDefaults() {
      this.sourceOverrides = {};
      this.sourceInitialOptions = clone(this.sourceDefaults);
      this.draft.options = clone(this.sourceDefaults);
      this.normalizeSourceStrategy();
      this.resetSourceLimitModes();
    },
    normalizeSourceStrategy() {
      if (this.editingId === "ecnu_openalex_papers") this.draft.options.sync_strategy = openAlexStrategy(this.draft.options);
    },
    setSourceStrategy(strategy) {
      this.draft.options.sync_strategy = strategy;
      if (this.editingId === "ecnu_openalex_papers" && strategy === "publication") {
        this.draft.options.from_updated_date = null;
      }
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
  },
};
