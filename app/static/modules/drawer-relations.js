import { api } from "../api.js";
import { blankList } from "./shared.js?v=workbench-modules";

const relationPageSize = 10;
const relationSearchPageSize = 8;
const relationKey = row => row.id + ":" + row.faculty_id;

export default {
  data() {
    return {
      related: {}, relatedExcluded: {}, relationReasons: {}, relationSession: null, relationSearch: {}, relationEdits: {},
    };
  },
  methods: {
    isRelationSession(token) {
      return token === this.recordSession && token === this.relationSession && this.modal === "record" && !!this.editingId;
    },
    async loadRelated(target, offset = 0, token = this.recordSession, excluded = false) {
      if (!this.isRelationSession(token)) return;
      const { editKind, editingId } = this;
      const lists = excluded ? this.relatedExcluded : this.related;
      const previous = lists[target] || { ...blankList(), offset: 0 };
      lists[target] = { ...previous, loading: true, error: "" };
      const loading = lists[target];
      const isCurrent = () => this.isRelationSession(token) && lists[target] === loading;
      try {
        const query = { offset, limit: relationPageSize };
        if (editKind === "faculty") query.target = target;
        if (excluded) query.excluded = true;
        const result = await api(`records/${editKind}/${editingId}/related?${new URLSearchParams(query)}`);
        if (!isCurrent()) return;
        if (result.source_created_at !== this.original?.created_at) {
          throw new Error("关联档案已变化，请重新打开档案后操作");
        }
        if (offset && !result.items.length) {
          const last = Math.max(0, Math.floor((result.total - 1) / relationPageSize) * relationPageSize);
          return this.loadRelated(target, last, token, excluded);
        }
        lists[target] = { ...result, offset };
      } catch (err) {
        if (isCurrent()) lists[target] = { ...previous, loading: false, error: err.message };
      }
    },
    loadExcluded(target, offset = 0, token = this.recordSession) {
      return this.loadRelated(target, offset, token, true);
    },
    relationKey,
    relationReason(target, row) {
      return this.relationReasons[target]?.[relationKey(row)];
    },
    async toggleRelationReason(target, row) {
      const token = this.recordSession;
      if (!this.isRelationSession(token)) return;
      this.relationReasons[target] ||= {};
      const list = this.relationReasons[target];
      const key = relationKey(row);
      if (list[key]) {
        delete list[key];
        return;
      }
      list[key] = { loading: true };
      const pending = list[key];
      const isCurrent = () => this.isRelationSession(token) && this.relationReasons[target] === list && list[key] === pending;
      const kind = this.editKind, owner = kind === "faculty" ? row.faculty_id || this.editingId : this.editingId;
      try {
        const data = await api(`records/${kind}/${owner}/related/${target}/${row.id}/evidence`);
        if (isCurrent()) list[key] = { data };
      } catch (err) {
        if (isCurrent()) list[key] = { error: err.message };
      }
    },
    relationSource(id) {
      if (!id) return "来源未记录";
      if (id === "manual") return "人工关联";
      return id === "cnki_manual_export" ? "知网导出" : this.sourceName(id);
    },
    relationLabel(target) {
      return { papers: "论文", patents: "专利", faculty: "教师" }[target];
    },
    relationCandidateInfo(target, row) {
      const v = row.values;
      if (target === "faculty") return [this.unitName(row.org_unit_id) || v["所属学院/系"] || "院系未填写",
        v["职称"] || "职称未填写"].join(" · ");
      if (target === "papers") return [v["第一作者"] || "第一作者未填写", v["发表年份"] || "年份未填写"].join(" · ");
      return [v["专利号"] || "专利号未填写", v["授权年份"] || "年份未填写"].join(" · ");
    },
    async toggleRelationSearch(target) {
      const token = this.recordSession;
      if (!this.isRelationSession(token)) return;
      if (this.relationSearch[target]) {
        delete this.relationSearch[target];
        return;
      }
      this.relationSearch[target] = { q: "", submitted: "", items: null, total: 0, offset: 0, error: "", loading: false, request: 0 };
      await this.$nextTick();
      if (this.isRelationSession(token) && this.relationSearch[target]) {
        this.$refs.dialog.querySelector("#relation-query-" + target)?.focus();
      }
    },
    async searchRelations(target, offset = 0) {
      const token = this.recordSession;
      const search = this.relationSearch[target];
      if (!this.isRelationSession(token) || !search) return;
      const q = search.q.trim(), request = ++search.request;
      if (q !== search.submitted) offset = 0;
      search.submitted = q;
      search.items = null; search.error = ""; search.loading = !!q;
      if (!q) return;
      const isCurrent = () => this.isRelationSession(token) &&
        this.relationSearch[target] === search && search.request === request;
      const query = new URLSearchParams({ q, limit: relationSearchPageSize, related_kind: this.editKind, related_id: this.editingId });
      if (offset) query.set("offset", offset);
      try {
        const response = await api(`records/${target}?${query}`);
        if (!isCurrent() || search.q.trim() !== q) return;
        if (response.source_created_at !== this.original?.created_at) {
          search.error = "关联档案已变化，请重新打开档案后操作";
          return;
        }
        if (offset && !response.items.length) {
          const last = Math.max(0, Math.floor((response.total - 1) / relationSearchPageSize) * relationSearchPageSize);
          if (last < offset) return await this.searchRelations(target, last);
        }
        Object.assign(search, { items: response.items, total: response.total, offset });
      } catch (err) {
        if (isCurrent() && search.q.trim() === q) search.error = err.message;
      } finally {
        if (isCurrent()) search.loading = false;
      }
    },
    pageRelationSearch(target, direction) {
      const search = this.relationSearch[target];
      return this.searchRelations(target, Math.max(0, search.offset + direction * relationSearchPageSize));
    },
    async changeRelated(target, row, action = "include") {
      const token = this.recordSession;
      if (!this.isRelationSession(token) || this.saving || this.relationEdits[target]?.busy ||
          (action === "include" && row.already_related)) return;
      const kind = this.editKind, id = this.editingId, targetId = row.id;
      const owner = kind === "faculty" ? row.faculty_id || id : id;
      const identities = { source_created_at: owner === id ? this.original?.created_at : row.faculty_created_at,
        target_created_at: row.created_at };
      if (!identities.source_created_at || !identities.target_created_at) {
        this.relationEdits[target] = { busy: false, error: "关联档案已变化，请重新打开档案后操作" };
        return;
      }
      const offset = this.related[target]?.offset || 0;
      if (action === "confirm" && !await this.askConfirm("确认历史关联",
          `确认与「${row.title}」的关联？此后自动刷新将保留这条人工决定。`, "确认关联")) return;
      if (action === "exclude" && !await this.askConfirm("解除关联",
          `确定解除与「${row.title}」的关联？解除后，自动刷新科研关联不会再重新挂回这条记录。`, "解除关联")) return;
      if (action === "restore" && !await this.askConfirm("恢复自动判断",
          `撤销「${row.title}」的人工解除决定后，将在下次科研关联刷新时重新自动判断。`, "恢复自动判断")) return;
      if (!this.isRelationSession(token) || this.saving || this.relationEdits[target]?.busy) return;
      this.relationEdits[target] = { busy: true, error: "" };
      try {
        const path = `records/${kind}/${owner}`;
        const query = new URLSearchParams(identities);
        if (action === "restore") await api(`${path}/related-overrides/${target}/${targetId}?${query}`, "DELETE");
        else if (action === "exclude") await api(`${path}/related/${target}/${targetId}?${query}`, "DELETE");
        else await api(`${path}/related`, "POST", { target, target_id: targetId, ...identities });
        if (!this.isRelationSession(token)) return;
        delete this.relationReasons[target];
        const updates = [this.loadRelated(target, offset, token),
          this.loadExcluded(target, this.relatedExcluded[target]?.offset || 0, token)];
        if (this.relationSearch[target]) updates.push(this.searchRelations(target, this.relationSearch[target].offset));
        if (this.page === "units") updates.push(this.loadUnitAssets());
        if (this.page === "library" && this.appliedFilter.link_review) updates.push(this.loadRecords());
        await Promise.all(updates);
        if (this.isRelationSession(token)) {
          this.showNotice({ exclude: "关联已解除", restore: "已恢复自动判断，下次科研关联刷新时生效" }[action] || "人工关联已添加");
        }
      } catch (err) {
        if (this.isRelationSession(token)) this.relationEdits[target].error = err.message;
      } finally {
        if (this.isRelationSession(token)) this.relationEdits[target].busy = false;
      }
    },
    relationEvidence(value) {
      if (value?.startsWith("legacy:")) return "历史待核 · 原依据为" + this.relationEvidence(value.slice(7));
      return { orcid: "ORCID", email: "署名邮箱", profile_doi: "教师主页成果 DOI",
        author_id: "已核对作者 ID", name_unit: "全名与署名院系", patent_unit: "专利同院系唯一姓名",
        cnki_profile: "教师档案题名与刊名", cnki_alias: "知网独著与院系别名或下属单位",
        cnki_appointment: "知网独著与官网任职",
        unique_school_name: "校内姓名唯一", cnki_unit: "知网同院系姓名",
        school_name: "全校科研教师唯一姓名", support_name: "支撑单位唯一姓名",
        profile_patent_number: "教师主页专利号一致", profile_patent_title: "教师主页专利名称一致",
        ipc_peer: "其他专利的分类小组和共同发明人一致", co_inventors: "共同发明记录", coauthor: "已关联的合著论文",
        topic_match: "研究方向或论文主题", ipc_match: "已核对的专利分类", manual: "人工关联" }[value] || value;
    },
  },
};
