import { api } from "../api.js";

export default {
  data() {
    return {
      dashboard: {}, dashboardUnavailable: false, dashboardReadAt: "",
      metrics: [{ id: "inserted", label: "新增" }, { id: "updated", label: "更新" }, { id: "failed", label: "失败" }],
      selectedMetric: "inserted", selectedDay: "",
    };
  },
  computed: {
    paperCoreTotal() {
      const progress = this.dashboard.paper_core_problem;
      return progress ? progress.filled + progress.pending : 0;
    },
    paperCorePercent() {
      return this.paperCoreTotal ? Math.round(this.dashboard.paper_core_problem.filled / this.paperCoreTotal * 1000) / 10 : 0;
    },
    coveragePercent() {
      const eligible = Number(this.dashboard.eligible || 0);
      if (!eligible) return 0;
      return Math.min(100, Math.round((Number(this.dashboard.covered || 0) / eligible) * 1000) / 10);
    },
    trendRange() {
      const values = this.dashboard.trend;
      return values?.length ? values[0].date.slice(5) + " 至 " + values.at(-1).date.slice(5) : "";
    },
    chartTicks() {
      const largest = Math.max(0, ...(this.dashboard.trend || []).map(day => Number(day[this.selectedMetric]) || 0));
      const targetStep = Math.max(1, largest / 5);
      const magnitude = 10 ** Math.floor(Math.log10(targetStep));
      const step = [1, 2, 2.5, 5, 10].map(factor => factor * magnitude)
        .find(candidate => Number.isInteger(candidate) && candidate >= targetStep);
      const intervals = Math.max(step === 1 ? 4 : 1, Math.ceil(largest / step));
      return Array.from({ length: intervals + 1 }, (_, index) => (intervals - index) * step);
    },
    metricLabel() { return this.metrics.find(item => item.id === this.selectedMetric).label; },
  },
  methods: {
    async loadDashboard() {
      if (this.page === "dashboard") this.error = "";
      try {
        this.dashboard = await api("dashboard");
        this.dashboardUnavailable = false;
        this.dashboardReadAt = new Date().toISOString();
      } catch (err) {
        this.dashboardUnavailable = true;
        if (this.page === "dashboard") this.error = err.message;
      }
    },
    async seedExample() {
      try {
        const result = await api("demo/seed", "POST", {});
        await this.loadDashboard();
        this.showNotice(result.inserted ? "已载入内置示例" : "内置示例已存在");
      } catch (err) { this.error = err.message; }
    },
    barHeight(value) { return value > 0 ? (value / this.chartTicks[0] * 100) + "%" : "0px"; },
    openResearchReview(kind, review = "") { return this.navigate("library", { kind, review }); },
    openPaperProgress(state) { return this.navigate("library", { kind: "papers", core_problem_state: state }); },
    reviewSegment(count, total) { return (total ? count / total * 100 : 0) + "%"; },
  },
};
