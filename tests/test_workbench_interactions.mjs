import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

let workbench;
globalThis.Vue = {
  createApp(options) {
    workbench = options;
    return { mount() {} };
  },
};
const { composeWorkbench } = await import("../app/static/workbench.js");
delete globalThis.Vue;
const { readRoute } = await import("../app/static/route.js");

const json = value => Response.json(value);
const noContent = () => new Response(null, { status: 204 });

test("late failures from another page preserve the current error", async () => {
  for (const [page, load] of [["library", "loadRecords"], ["dashboard", "loadDashboard"],
                              ["sources", "loadSources"], ["units", "loadUnits"]]) {
    const state = makeWorkbench();
    state.page = page;
    globalThis.fetch = async () => { throw new Error("late failure"); };
    const pending = state[load]();
    state.page = page === "dashboard" ? "library" : "dashboard";
    state.error = "current";
    await pending;
    assert.equal(state.error, "current", page);
  }
});

test("quick review forgets the changed record but retains other page selections", async () => {
  const state = makeWorkbench();
  state.selectAllMatches = false;
  state.page = "library";
  state.records = { total: 2, items: [{ id: 1, created_at: "a", updated_at: "b" }] };
  state.selectedRecords = [...state.records.items, { id: 2, created_at: "c", updated_at: "d" }];
  state.loadRecords = async () => {};
  state.showNotice = () => {};
  globalThis.fetch = async () => noContent();
  await state.quickReview(state.records.items[0], "approved");
  assert.equal(state.selectionCount, 1);
  assert.equal(state.selectedRecords[0].id, 2);
  assert.equal(readRoute("#sources?tab=runs&filter=running").filter, "running");
});

function dialog() {
  return {
    open: false,
    showModal() { this.open = true; },
    close() { this.open = false; },
    querySelector() { return null; },
  };
}

function makeWorkbench(kind = "papers") {
  globalThis.location = { hash: "#library?kind=" + kind };
  const state = workbench.data();
  state.$nextTick = callback => Promise.resolve().then(callback);
  state.$refs = { dialog: dialog(), confirmDialog: dialog() };
  for (const [key, method] of Object.entries(workbench.methods)) state[key] = method.bind(state);
  for (const [key, getter] of Object.entries(workbench.computed)) {
    Object.defineProperty(state, key, { get: getter.bind(state) });
  }
  state.schema = {
    papers: { label: "论文", title: "论文标题", sections: [] },
    faculty: { label: "师资团队", title: "姓名", sections: [] },
  };
  state.page = "library";
  state.kind = state.appliedKind = kind;
  state.query = "光学";
  state.appliedFilter = state.libraryFilters();
  state.records = { total: 1, items: [{ id: 17 }] };
  state.selectAllMatches = true;
  state.setAddress = () => {};
  state.showNotice = () => {};
  return state;
}

test("run logs open at the tail, allow earlier pages and keep filtering through polling", async () => {
  const state = makeWorkbench();
  const requests = [];
  const run = { id: 61, status: "partial" };
  const logs = ids => ids.map(id => ({ id, level: id === 1 ? "error" : "info", message: String(id) }));
  globalThis.fetch = async url => {
    const query = new URL(url, "http://local.test").searchParams;
    requests.push(Object.fromEntries(query));
    if (query.get("level") === "error") {
      return json({ run, logs: logs(query.has("after") ? [] : [1]), has_older: false });
    }
    if (query.get("before") === "401") return json({ run, logs: logs([201, 400]), has_older: true });
    if (query.get("before") === "201") return json({ run, logs: logs([1, 200]), has_older: false });
    return json({ run, logs: logs([401, 601]), has_older: true });
  };
  await state.selectRun(61);
  assert.deepEqual(state.runLogs.map(line => line.id), [401, 601]);
  assert.equal(state.runLogHasOlder, true);
  await state.loadOlderLogs();
  assert.deepEqual(state.runLogs.map(line => line.id), [201, 400]);
  await state.loadLogs(61);
  assert.equal(state.runLogHistory, true);
  await state.loadOlderLogs();
  assert.deepEqual(state.runLogs.map(line => line.id), [1, 200]);
  assert.equal(state.runLogHasOlder, false);
  await state.loadLogs(61, { latest: true });
  assert.equal(state.runLogHistory, false);
  await state.setRunLogLevel("error");
  await state.loadLogs(61);
  assert.deepEqual(state.runLogs.map(line => line.id), [1]);
  assert.deepEqual(requests, [
    { latest: "true" }, { before: "401" }, { before: "201" }, { latest: "true" },
    { latest: "true", level: "error" }, { after: "1", level: "error" },
  ]);
});

test("relation search exposes the ninth match and resets pagination for a new term", async () => {
  const state = makeWorkbench();
  state.modal = "record";
  state.editKind = "papers";
  state.editingId = 17;
  state.relationSession = state.recordSession;
  const requests = [];
  globalThis.fetch = async url => {
    const query = new URL(url, "http://local.test").searchParams;
    requests.push([query.get("q"), query.get("limit"), query.get("offset")]);
    const items = Array.from({ length: 9 }, (_, index) => ({ id: index + 1 }));
    const offset = Number(query.get("offset"));
    return json({ total: items.length, items: items.slice(offset, offset + Number(query.get("limit"))) });
  };
  await state.toggleRelationSearch("faculty");
  const search = state.relationSearch.faculty;
  search.q = "同名";
  await state.searchRelations("faculty");
  assert.equal(search.total, 9);
  assert.equal(search.items.length, 8);
  await state.pageRelationSearch("faculty", 1);
  assert.equal(search.offset, 8);
  assert.deepEqual(search.items.map(item => item.id), [9]);
  search.q = "另一关键词";
  await state.pageRelationSearch("faculty", 1);
  assert.equal(search.offset, 0);
  assert.deepEqual(requests, [["同名", "8", null], ["同名", "8", "8"], ["另一关键词", "8", null]]);
});

test("the actual record editor freezes input while a save is pending and restores it on failure", async () => {
  const html = readFileSync(new URL("../app/static/index.html", import.meta.url), "utf8");
  const start = html.indexOf('class="record-edit-fields"');
  const editor = html.slice(start, html.indexOf('<section class="subform" v-for="(relation, target)', start));
  assert.match(editor, /^class="record-edit-fields" :disabled="saving"/);
  assert.match(editor, /v-model="draft.values\[field.name\]"/);
  assert.match(editor, /draft.values\[section.name\].push/);
  assert.match(editor, /v-model="item\[field.name\]"/);
  assert.match(editor, /<\/section>\s*<\/fieldset>/);

  const state = makeWorkbench("faculty");
  state.modal = "record";
  state.recordMode = "edit";
  state.editKind = "faculty";
  state.editingId = 7;
  state.original = { id: 7, updated_at: "previous", values: { 姓名: "原名" } };
  state.draft = { values: { 姓名: "正在保存的编辑" } };
  let reply;
  let attempts = 0;
  globalThis.fetch = (_url, init) => {
    attempts++;
    assert.equal(JSON.parse(init.body).values.姓名, "正在保存的编辑");
    return new Promise(resolve => { reply = resolve; });
  };
  const saving = state.saveModal();
  assert.equal(state.saving, true);
  await state.saveModal();
  assert.equal(attempts, 1);
  reply(Response.json({ detail: "记录刚被更新" }, { status: 409 }));
  await saving;
  assert.equal(state.saving, false);
  assert.equal(state.recordMode, "edit");
  assert.equal(state.draft.values.姓名, "正在保存的编辑");
  assert.equal(state.modalError, "记录刚被更新");
});

test("bulk review and paper enrichment send the scope displayed at confirmation", async () => {
  globalThis.document = { activeElement: null };
  const sent = [];
  globalThis.fetch = async (url, init) => {
    if (init.method === "POST") sent.push([url, JSON.parse(init.body)]);
    return json(url.endsWith("/batch-review") ? { updated: 1 } : null);
  };

  const faculty = makeWorkbench("faculty");
  faculty.selectAllMatches = false;
  const chosen = { id: 17, created_at: "created", updated_at: "updated" };
  faculty.selectedRecords = [chosen];
  faculty.loadRecords = async () => {};
  const review = faculty.bulkReview("approved");
  assert.match(faculty.confirmation.message, /1 条师资记录/);
  faculty.selectedRecords.push({ ...chosen, id: 33 });
  faculty.answerConfirm(true);
  await review;
  assert.equal(faculty.error, "");

  const papers = makeWorkbench();
  const extract = papers.startPaperTask();
  assert.match(papers.confirmation.message, /执行时符合当前筛选条件的全部论文/);
  assert.doesNotMatch(papers.confirmation.message, /1 篇/);
  papers.appliedFilter.q = "后续变化";
  papers.answerConfirm(true);
  await extract;

  assert.deepEqual(sent, [
    ["/api/records/faculty/batch-review", { targets: [chosen], target: "approved" }],
    ["/api/enrich/papers/jobs", { q: "光学", review: "", core_problem_state: "all", filtered: true }],
  ]);
});

test("a reused record ID cannot inherit the old row's selected versions", () => {
  const state = makeWorkbench();
  state.selectAllMatches = false;
  state.records.items = [{ id: 17, created_at: "old", updated_at: "v1" }];
  state.selectRecord(17, true);
  state.records.items = [{ id: 17, created_at: "new", updated_at: "v2" }];
  assert.equal(state.recordSelected(17), false);
  assert.deepEqual(state.captureBulkIntent("ignored").scope.targets,
    [{ id: 17, created_at: "old", updated_at: "v1" }]);
  state.toggleSelection();
  assert.equal(state.recordSelected(17), true);
  assert.deepEqual(state.captureBulkIntent("ignored").scope.targets,
    [{ id: 17, created_at: "new", updated_at: "v2" }]);
});

test("loading a changed filter cancels a pending confirmation", async () => {
  globalThis.document = { activeElement: null };
  const methods = [];
  globalThis.fetch = async (_url, init) => {
    methods.push(init.method);
    return json({ total: 1, items: [{ id: 23 }] });
  };
  const state = makeWorkbench();
  const review = state.bulkReview("approved");
  await Promise.resolve();
  assert.equal(state.$refs.confirmDialog.open, true);
  state.query = "新筛选";
  await state.loadRecords();
  assert.equal(state.$refs.confirmDialog.open, false);
  assert.equal(state.confirmation, null);
  state.answerConfirm(true);
  await review;
  assert.deepEqual(methods, ["GET"]);
});

test("confirming a pending action cannot write after the address has changed", async () => {
  globalThis.document = { activeElement: null };
  let requests = 0;
  globalThis.fetch = async () => { requests++; return json({ updated: 1 }); };
  const state = makeWorkbench();
  const review = state.bulkReview("approved");
  location.hash = "#library?kind=faculty";
  state.answerConfirm(true);
  await review;
  assert.equal(requests, 0);
});

test("closing or replacing a drawer discards late record responses", async () => {
  globalThis.document = { activeElement: null };
  const units = [];
  let finishAttachments;
  let requestedAttachments;
  const attachmentsStarted = new Promise(resolve => { requestedAttachments = resolve; });
  const attachmentPaths = [];
  globalThis.fetch = async url => {
    if (url === "/api/units") return new Promise(resolve => units.push(resolve));
    if (url.endsWith("/attachments")) {
      attachmentPaths.push(url);
      requestedAttachments();
      return new Promise(resolve => { finishAttachments = resolve; });
    }
    return json({ total: 0, items: [] });
  };
  const state = makeWorkbench();
  const first = state.openRecord({ id: 11, values: { 论文标题: "论文甲", 技术摘要: "摘要甲" } });
  const second = state.openRecord({ id: 22, values: { 论文标题: "论文乙", 技术摘要: "摘要乙" } });
  assert.equal(units.length, 2);
  units[1](json([]));
  await attachmentsStarted;
  units[0](json([]));
  await first;
  assert.equal(state.modalTitle, "论文乙");
  assert.equal(state.editingId, 22);
  assert.equal(state.draft.values.技术摘要, "摘要乙");
  assert.deepEqual(attachmentPaths, ["/api/records/papers/22/attachments"]);

  state.closeRecordSession();
  finishAttachments(json([{ filename: "晚到的原件" }]));
  await second;
  assert.equal(state.$refs.dialog.open, false);
  assert.equal(state.modal, "");
  assert.deepEqual(state.originals, []);
});

test("faculty keywords span the record drawer while short metadata stays in two columns", () => {
  const state = makeWorkbench("faculty");
  state.editKind = "faculty";
  state.schema.faculty.fields = [{ name: "所属学院/系" }, { name: "职称" }, { name: "研究方向关键词" }];
  state.original = { values: { "所属学院/系": "计算机科学与技术学院", 职称: "教授",
    研究方向关键词: "数据管理与信息系统,Web数据管理,中文Web基础设施,Web搜索与挖掘" } };
  assert.deepEqual(state.detailFields.map(({ name, wide }) => [name, wide]), [
    ["所属学院/系", false], ["职称", false], ["研究方向关键词", true],
  ]);
});

test("patent list columns and read-only drawer display identifiers and both publication stages", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench("patents");
  const names = ["专利号", "申请号", "申请日", "公开/公告号", "公开/公告日"];
  state.schema.patents = { label: "专利", title: "专利名称", sections: [],
    fields: ["专利名称", ...names, "授权年份"].map(name => ({ name })) };
  const values = {
    专利名称: "专利样本", 专利号: "202611232307", 申请号: "CN202611232307.3", 申请日: "2026-08-14",
    "公开/公告号": "CN122799983B", "公开/公告日": "2026-10-30", 授权年份: 2026,
  };
  const row = { id: 80, values, locked_fields: ["申请号"] };
  const publications = [
    { stage: "grant_announcement", full_number: "CN122799983B", pub_date: "2026-10-30" },
    { stage: "application_publication", full_number: "CN122799983A", pub_date: "2026-09-30" },
  ];
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    if (url === "/api/records/patents/80") return json({ ...row, publications });
    if (url === "/api/units" || url.endsWith("/attachments")) return json([]);
    return json({ total: 0, items: [] });
  };
  const columns = [
    { label: "申请号", value: "CN202611232307.3" },
    { label: "公开/公告号", value: "CN122799983B" },
    { label: "授权年份", value: 2026 },
  ];
  assert.deepEqual(state.columnLabels("patents"), columns.map(column => column.label));
  assert.deepEqual(state.rowColumns(row), columns);
  assert.deepEqual(state.rowColumns({ values: { 专利号: "202611232307" } })[0], { label: "申请号", value: "" });
  state.unitKind = "patents";
  state.unitRecords = { items: [row], total: 1 };
  assert.deepEqual(state.unitRecordRows[0].secondary, columns);
  await state.openRecord(row, "patents", "read", true);
  assert.equal(requests.filter(url => url === "/api/records/patents/80").length, 1);
  assert.deepEqual(state.patentIdentifiers, names.map(name => ({ name, text: values[name] })));
  assert.deepEqual(state.detailFields.map(field => field.name), ["授权年份"]);
  assert.equal(state.isFieldLocked("申请号"), true);
  assert.deepEqual(state.original.publications.map(publication =>
    [state.publicationStage(publication.stage), publication.full_number, publication.pub_date]), [
    ["授权公告", "CN122799983B", "2026-10-30"], ["申请公布", "CN122799983A", "2026-09-30"],
  ]);
  assert.equal(row.publications, undefined);
});

test("a stale patent-detail response cannot replace the next drawer's publications", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench("patents");
  state.schema.patents = { label: "专利", title: "专利名称", sections: [] };
  let started, finish;
  const pending = new Promise(resolve => { started = resolve; });
  const detailRequests = [];
  globalThis.fetch = async url => {
    if (/^\/api\/records\/patents\/\d+$/.test(url)) {
      detailRequests.push(url);
      started();
      return new Promise(resolve => { finish = resolve; });
    }
    if (url === "/api/units" || url.endsWith("/attachments")) return json([]);
    return json({ total: 0, items: [] });
  };
  const first = state.openRecord({ id: 80, values: { 专利名称: "专利甲" } });
  await pending;
  const publications = [{ stage: "publication", full_number: "WO2026100001A1", pub_date: "" }];
  await state.openRecord({ id: 81, values: { 专利名称: "专利乙" }, publications });
  finish(json({ publications: [{ stage: "grant_announcement", full_number: "CN122799983B" }] }));
  await first;
  assert.deepEqual(detailRequests, ["/api/records/patents/80"]);
  assert.equal(state.editingId, 81);
  assert.deepEqual(state.original.publications, publications);
});

test("cancelling unlink or switching records during confirmation sends no write", async () => {
  globalThis.document = { activeElement: null };
  const requests = [];
  globalThis.fetch = async (url, init) => { requests.push([url, init.method]); return noContent(); };
  const state = makeWorkbench();
  Object.assign(state, { modal: "record", editingId: 17, editKind: "papers", relationSession: state.recordSession,
    original: { created_at: "paper-17" } });
  const row = { id: 4, title: "李老师", created_at: "teacher-4" };
  const cancelled = state.changeRelated("faculty", row, "exclude");
  assert.match(state.confirmation.message, /自动刷新科研关联不会再重新挂回/);
  state.answerConfirm(false);
  await cancelled;

  const expired = state.changeRelated("faculty", row, "exclude");
  state.recordSession++;
  state.editingId = 18;
  state.answerConfirm(true);
  await expired;
  assert.deepEqual(requests, []);
});

test("late add and unlink responses leave the newer drawer untouched", async () => {
  globalThis.document = { activeElement: null };
  for (const remove of [false, true]) {
    const state = makeWorkbench();
    Object.assign(state, { modal: "record", page: "units", editingId: 17, editKind: "papers",
      relationSession: state.recordSession, original: { created_at: "paper-17" } });
    let reply;
    const requests = [];
    globalThis.fetch = (url, init) => new Promise(resolve => { requests.push([url, init.method]); reply = resolve; });
    const promise = state.changeRelated("faculty", { id: 4, title: "李老师", created_at: "teacher-4" },
      remove ? "exclude" : "include");
    if (remove) { state.answerConfirm(true); await Promise.resolve(); }
    assert.deepEqual(requests, [[remove ? "/api/records/papers/17/related/faculty/4?source_created_at=paper-17&target_created_at=teacher-4" :
      "/api/records/papers/17/related", remove ? "DELETE" : "POST"]]);
    state.closeRecordSession();
    Object.assign(state, { modal: "record", editingId: 22, relationSession: state.recordSession,
      related: { faculty: { items: [{ id: 5 }], total: 1 } }, relationEdits: {} });
    state.loadUnitAssets = async () => assert.fail("Discarded response refreshed the units page");
    reply(remove ? noContent() : json({ evidence: "manual" }));
    await promise;
    assert.equal(requests.length, 1);
    assert.equal(state.related.faculty.items[0].id, 5);
    assert.deepEqual(state.relationEdits, {});
  }
});

test("candidate requests discard out-of-order terms and closed sessions", async () => {
  const state = makeWorkbench();
  Object.assign(state, { modal: "record", editingId: 17, editKind: "papers", relationSession: state.recordSession });
  const pending = [];
  globalThis.fetch = url => new Promise(resolve => pending.push([url, resolve]));
  await state.toggleRelationSearch("faculty");
  const search = state.relationSearch.faculty;
  search.q = "王";
  const older = state.searchRelations("faculty");
  search.q = "王老师";
  const current = state.searchRelations("faculty");
  const query = new URL(pending[1][0], "http://localhost").searchParams;
  assert.deepEqual(Object.fromEntries(query), { q: "王老师", limit: "8", related_kind: "papers", related_id: "17" });
  pending[1][1](json({ items: [{ id: 6, already_related: true }] }));
  await current;
  pending[0][1](json({ items: [{ id: 5 }] }));
  await older;
  assert.deepEqual(search.items, [{ id: 6, already_related: true }]);
  const late = state.searchRelations("faculty");
  state.closeRecordSession();
  pending[2][1](json({ items: [{ id: 7 }] }));
  await late;
  assert.equal(search.items, null);
});

test("unlink uses the actual faculty profile, backs up from an empty page and refreshes unit counts", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench("faculty");
  Object.assign(state, { modal: "record", page: "units", editingId: 17, editKind: "faculty",
    relationSession: state.recordSession, original: { created_at: "primary-17" },
    related: { papers: { offset: 10, total: 11, items: [{ id: 12 }] } } });
  let unitRefresh = 0;
  state.loadUnitAssets = async () => { unitRefresh++; };
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push([url, init.method]);
    if (init.method === "DELETE") return noContent();
    const offset = new URL(url, "http://localhost").searchParams.get("offset");
    return json({ source_created_at: "primary-17", total: 10, items: offset === "0" ? [{ id: 21 }] : [] });
  };
  const promise = state.changeRelated("papers", { id: 12, title: "论文", faculty_id: 8,
    faculty_created_at: "actual-8", created_at: "paper-12" }, "exclude");
  state.answerConfirm(true);
  await promise;
  assert.equal(unitRefresh, 1);
  assert.equal(state.related.papers.offset, 0);
  assert.equal(state.related.papers.total, 10);
  assert.deepEqual(requests, [
    ["/api/records/faculty/8/related/papers/12?source_created_at=actual-8&target_created_at=paper-12", "DELETE"],
    ["/api/records/faculty/17/related?offset=10&limit=10&target=papers", "GET"],
    ["/api/records/faculty/17/related?offset=0&limit=10&target=papers&excluded=true", "GET"],
    ["/api/records/faculty/17/related?offset=0&limit=10&target=papers", "GET"],
  ]);
});

test("reason requests use the actual linked profile and discard late results across drawer sessions", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench("faculty");
  Object.assign(state, { modal: "record", editingId: 17, editKind: "faculty", relationSession: state.recordSession });
  const row = { id: 6, faculty_id: 18 };
  const pending = [];
  globalThis.fetch = url => new Promise(resolve => pending.push([url, resolve]));
  const first = state.toggleRelationReason("papers", row);
  assert.equal(state.relationReason("papers", row).loading, true);
  assert.equal(pending[0][0], "/api/records/faculty/18/related/papers/6/evidence");
  state.closeRecordSession();
  Object.assign(state, { modal: "record", editingId: 22, relationSession: state.recordSession, relationReasons: {} });
  const second = state.toggleRelationReason("papers", row);
  pending[1][1](json({ author_name: "正确署名" }));
  await second;
  pending[0][1](json({ author_name: "迟到署名" }));
  await first;
  assert.equal(state.relationReason("papers", row).data.author_name, "正确署名");
});

test("excluded decisions can be relinked or restored to automatic after confirmation, while cancelling never writes", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench("faculty");
  Object.assign(state, { modal: "record", editingId: 17, editKind: "faculty", relationSession: state.recordSession,
    original: { created_at: "primary-17" } });
  const row = { id: 6, faculty_id: 18, faculty_created_at: "actual-18", created_at: "paper-6", title: "样本论文" };
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([url, init.method, init.body ? JSON.parse(init.body) : null]);
    return init.method === "DELETE" ? noContent() : json({ source_created_at: "primary-17", total: 0, items: [] });
  };
  const cancelled = state.changeRelated("papers", row, "restore");
  assert.match(state.confirmation.message, /下次科研关联刷新/);
  state.answerConfirm(false);
  await cancelled;
  assert.deepEqual(calls, []);
  await state.changeRelated("papers", row, "relink");
  assert.deepEqual(calls[0], ["/api/records/faculty/18/related", "POST", { target: "papers", target_id: 6,
    source_created_at: "actual-18", target_created_at: "paper-6" }]);
  assert.equal(calls.length, 3);
  const restored = state.changeRelated("papers", row, "restore");
  state.answerConfirm(true);
  await restored;
  assert.deepEqual(calls[3], ["/api/records/faculty/18/related-overrides/papers/6?source_created_at=actual-18&target_created_at=paper-6",
    "DELETE", null]);
  assert(calls[5][0].endsWith("excluded=true"));
});

test("unit scope round-trips through the library URL and both bulk selection modes", () => {
  const state = makeWorkbench();
  for (const kind of ["faculty", "papers", "patents", "projects"]) {
    const scope = readRoute("#library?kind=" + kind + "&unit_id=42");
    assert.equal(scope.libraryUnitId, 42);
  }
  for (const hash of ["#library?kind=papers&unit_id=-1", "#library?kind=papers&unit_id=0",
    "#library?kind=papers&unit_id=1.5", "#library?kind=services&unit_id=42"]) {
    assert.equal(readRoute(hash).libraryUnitId, null);
  }
  state.libraryUnitId = 42;
  state.units = [{ id: 41, name: "华东师范大学", parent_id: null }, { id: 42, name: "计算机科学与技术学院", parent_id: 41 }];
  assert.equal(readRoute(state.libraryAddress()).libraryUnitId, 42);
  assert.equal(state.hasLibraryFilter, true);
  state.appliedFilter = state.libraryFilters();
  assert.deepEqual(state.filterSummary, ["“光学”", "计算机科学与技术学院"]);
  assert.deepEqual(state.captureBulkIntent("extract").scope, {
    q: "光学", review: "", core_problem_state: "all", unit_id: 42, filtered: true,
  });
  state.selectAllMatches = false;
  const target = { id: 17, created_at: "created", updated_at: "updated" };
  state.selectedRecords = [target];
  assert.deepEqual(state.captureBulkIntent("ignored").scope, { targets: [target], unit_id: 42 });
  assert.deepEqual(state.unitOptions.map(unit => [unit.id, unit.depth]), [[41, 0], [42, 1]]);
});

test("revisiting a unit discards an older listing and count response even for the same unit", async () => {
  globalThis.fetch = url => new Promise(resolve => pending.push([url, resolve]));
  const pending = [];
  const state = makeWorkbench();
  state.page = "units";
  state.units = [{ id: 41 }, { id: 42 }];
  const first = state.selectUnit(41);
  const second = state.selectUnit(42);
  const latest = state.selectUnit(41);
  assert.deepEqual(pending.map(([url]) => url.split("?")[0]), [
    "/api/records/faculty", "/api/units/41/counts",
    "/api/records/faculty", "/api/units/42/counts",
    "/api/records/faculty", "/api/units/41/counts",
  ]);
  const counts = { faculty: 1044, papers: 93, patents: 1, projects: 0 };
  pending[4][1](json({ items: [{ id: 17 }], total: 1044 }));
  pending[5][1](json(counts));
  await latest;
  for (const index of [0, 2]) {
    pending[index][1](json({ items: [], total: 0 }));
    pending[index + 1][1](json({ faculty: 0, papers: 0, patents: 0, projects: 0 }));
  }
  await Promise.all([first, second]);
  assert.deepEqual(state.unitCounts, counts);
  assert.equal(state.unitRecords.total, 1044);
});

test("continuous review carries the unit scope and only writes when there is a decision", async () => {
  globalThis.document = { activeElement: null };
  const state = makeWorkbench();
  state.modal = "record";
  state.original = { id: 31, review_status: "pending", updated_at: "2025-01-02" };
  state.reviewCursor = { kind: "papers", sort: "year_asc", filters: { unit_id: 42, q: "光学", year_from: 2020 } };
  state.loadRecords = async () => { calls.push(["reload"]); };
  state.showRecord = async record => { state.original = record; };
  state.showNotice = message => { state.notice = message; };
  const calls = [];
  const next = [{ id: 30, review_status: "pending" }, { id: 29, review_status: "pending" }];
  globalThis.fetch = async (url, init) => {
    const target = new URL(url, "http://local.test");
    calls.push(init.method === "GET"
      ? [init.method, target.searchParams.get("unit_id"), target.searchParams.get("after_id"),
        target.searchParams.get("year_from"), target.searchParams.get("sort")]
      : [init.method, target.pathname, JSON.parse(init.body).review_status]);
    if (init.method === "PATCH") return json({});
    const item = next.shift();
    return json({ items: item ? [item] : [] });
  };
  await state.reviewNext("ignored");
  assert.equal(state.original.id, 30);
  await state.reviewNext(null);
  assert.equal(state.original.id, 29);
  await state.reviewNext("approved");
  assert.equal(state.modal, "");
  assert.equal(state.notice, "已通过，后面没有待审核记录");
  assert.deepEqual(calls, [
    ["GET", "42", "31", "2020", "year_asc"], ["PATCH", "/api/records/papers/31", "ignored"], ["reload"],
    ["GET", "42", "30", "2020", "year_asc"],
    ["GET", "42", "29", "2020", "year_asc"], ["PATCH", "/api/records/papers/29", "approved"], ["reload"],
  ]);
});

test("year ranges and sort round-trip and invalid routes fall back safely", () => {
  const state = makeWorkbench();
  const route = readRoute("#library?kind=papers&year_from=2020&year_to=2023&sort=year_asc");
  Object.assign(state, route);
  const restored = readRoute(state.libraryAddress());
  assert.deepEqual([restored.yearFrom, restored.yearTo, restored.librarySort], [2020, 2023, "year_asc"]);
  assert.deepEqual(state.libraryFilters(), { q: "", review: "", core_problem_state: "all", year_from: 2020, year_to: 2023 });
  state.appliedFilter = state.libraryFilters();
  state.appliedSort = state.librarySort;
  assert.equal(state.captureBulkIntent("extract").scope.year_from, 2020);
  for (const hash of [
    "#library?kind=papers&year_from=2023&year_to=2020&sort=invalid",
    "#library?kind=faculty&year_from=2020&year_to=2023&sort=year_desc",
    "#library?kind=patents&year_from=1599&year_to=2201&sort=invalid",
  ]) {
    const result = readRoute(hash);
    assert.deepEqual([result.yearFrom, result.yearTo, result.librarySort], [null, null, "updated_desc"]);
  }
});

test("namesake review survives the route and stays in filtered and explicit batch scope", () => {
  for (const kind of ["papers", "patents"]) {
    const state = makeWorkbench(kind);
    Object.assign(state, readRoute(`#library?kind=${kind}&link_review=ambiguous&year_from=2020`));
    state.appliedFilter = state.libraryFilters();
    assert.equal(readRoute(state.libraryAddress()).linkReview, "ambiguous");
    assert.equal(state.hasLibraryFilter, true);
    assert(state.filterSummary.includes("同名待核对"));
    assert.equal(state.captureBulkIntent("approved").scope.link_review, "ambiguous");
    state.selectAllMatches = false;
    const target = { id: 17, created_at: "created", updated_at: "updated" };
    state.selectedRecords = [target];
    assert.deepEqual(state.captureBulkIntent("approved").scope, { targets: [target], year_from: 2020, link_review: "ambiguous" });
  }
  assert.equal(readRoute("#library?kind=faculty&link_review=ambiguous").linkReview, "all");
  assert.equal(readRoute("#library?kind=papers&link_review=invalid").linkReview, "all");
});

test("patent review scopes survive routing and display the original evidence", () => {
  for (const [scope, label] of [["legacy", "含历史待核关联"], ["unlinked", "未关联教师"]]) {
    const state = makeWorkbench("patents");
    Object.assign(state, readRoute("#library?kind=patents&link_review=" + scope));
    state.appliedFilter = state.libraryFilters();
    assert.equal(readRoute(state.libraryAddress()).linkReview, scope);
    assert(state.filterSummary.includes(label));
    assert.equal(state.captureBulkIntent("approved").scope.link_review, scope);
    assert.equal(readRoute("#library?kind=papers&link_review=" + scope).linkReview, "all");
    assert.equal(state.relationEvidence("legacy:patent_unit"), "历史待核 · 原依据为专利同院系唯一姓名");
  }
});

test("direct pagination clamps bounds, updates history, and discards invalid input", async () => {
  const state = makeWorkbench();
  state.records = { items: [], total: 43 };
  const requests = [];
  state.loadRecords = async address => requests.push([address, state.offset]);
  for (const input of ["9000", "not a page", "2.5", "-1", "2"]) {
    state.pageJump = input;
    await state.jumpToPage();
    assert.equal(state.pageJump, null);
  }
  assert.deepEqual(requests, [["push", 40], ["push", 0], ["push", 20]]);
  assert.match(state.libraryAddress(), /[?&]page=2/);
});

test("school progress links open the matching library filters", async () => {
  const state = makeWorkbench();
  const hashes = [];
  state.setAddress = hash => hashes.push(hash);
  state.restoreRoute = async () => {};
  await state.openResearchReview("faculty", "pending");
  await state.openResearchReview("projects");
  for (const status of ["filled", "pending", "no_abstract"]) await state.openPaperProgress(status);
  assert.deepEqual(hashes, [
    "#library?kind=faculty&review=pending", "#library?kind=projects",
    "#library?kind=papers&core_problem_state=filled", "#library?kind=papers&core_problem_state=pending",
    "#library?kind=papers&core_problem_state=no_abstract",
  ]);
});

test("policy full run passes a temporary page limit only when set", async () => {
  const state = makeWorkbench("policies");
  const requests = [];
  state.openRun = async () => {};
  globalThis.fetch = async (url, init) => {
    requests.push(JSON.parse(init.body));
    return Response.json({ id: 17 });
  };
  await state.startRun("shanghai_policies", "full", false, [], false, null, 20);
  await state.startRun("shanghai_policies", "full");
  assert.equal(requests[0].policy_page_limit, 20);
  assert.equal("policy_page_limit" in requests[1], false);
});

test("wechat link import submits a batch once and retains the paste if the request fails", async () => {
  const state = makeWorkbench("policies");
  let resolveRequest;
  const paste = "https://mp.weixin.qq.com/s/first\nhttps://mp.weixin.qq.com/s/second";
  const requests = [];
  const opened = [];
  state.openRun = async id => { opened.push(id); };
  state.showWechatImport = true;
  state.wechatLinks = paste;
  globalThis.fetch = async (url, init) => {
    requests.push([url, JSON.parse(init.body)]);
    return new Promise(resolve => { resolveRequest = resolve; });
  };

  const first = state.importWechatLinks();
  await state.importWechatLinks();
  assert.deepEqual(requests, [["/api/sources/shanghai_policies/run", { wechat_links: paste }]]);
  resolveRequest(Response.json({ detail: "此来源正在采集" }, { status: 409 }));
  await first;
  assert.equal(state.wechatLinks, paste);
  assert.equal(state.showWechatImport, true);

  const second = state.importWechatLinks();
  resolveRequest(json({ id: 73 }));
  await second;
  assert.deepEqual(opened, [73]);
  assert.equal(state.wechatLinks, "");
  assert.equal(state.showWechatImport, false);
});

test("the three-second source poll preserves a saved plan and another open plan draft", async t => {
  const state = makeWorkbench();
  state.page = "sources";
  state.restoreRoute = async () => {};
  globalThis.document = { hidden: false };
  globalThis.window = { addEventListener() {} };
  t.after(() => { delete globalThis.window; });
  let tick;
  t.mock.method(globalThis, "setInterval", (callback, delay) => {
    assert.equal(delay, 3000);
    tick = callback;
    return 1;
  });

  const initial = { id: "ecnu_faculty", enabled: false, cron: "20 3 * * 1" };
  const other = { id: "ecnu_openalex_papers", enabled: true, cron: "0 4 * * *" };
  state.sources = [initial, other];
  state.openPlanEditor(initial);
  state.openPlanEditor(other);
  state.sourceDrafts[initial.id].time = "05:15";
  const openDraft = state.sourceDrafts[other.id];
  openDraft.time = "06:45";
  let replyToPoll, polling;
  const loadSources = state.loadSources;
  state.loadSources = () => { polling = loadSources(); };
  globalThis.fetch = async (url, init) => {
    if (url === "/api/schema" || url === "/api/research-refresh") return json({});
    if (url === "/api/runs") return json([]);
    if (url === "/api/sources") return new Promise(resolve => { replyToPoll = resolve; });
    assert.equal(url, "/api/sources/ecnu_faculty");
    assert.equal(init.method, "PATCH");
    const schedule = JSON.parse(init.body);
    assert.deepEqual(schedule, { enabled: true, cron: "15 5 * * 1" });
    return json({ ...initial, ...schedule });
  };
  await workbench.mounted.call(state);
  tick();
  await state.savePlan(initial, true, true);
  assert.equal(state.sourceRevision, 1);
  replyToPoll(json([initial, other]));
  await polling;
  assert.deepEqual(state.sources[0], { ...initial, enabled: true, cron: "15 5 * * 1" });
  assert.equal(state.sourceDrafts[initial.id], undefined);
  assert.equal(state.sourceDrafts[other.id], openDraft);
  assert.equal(openDraft.time, "06:45");
});

test("OpenAlex opens with the effective update strategy and clears its date on switching back", () => {
  const state = makeWorkbench();
  const source = {
    id: "ecnu_openalex_papers", label: "OpenAlex", enabled: true, cron: "20 3 * * 1",
    options: { sync_strategy: "publication", from_updated_date: "2025-01-02", max_papers: 0 },
    option_overrides: { from_updated_date: "2025-01-02" },
  };
  state.showDialog = () => {};
  state.openSource(source);
  assert.equal(state.draft.options.sync_strategy, "updated");
  assert.equal(source.options.sync_strategy, "publication");
  state.setSourceStrategy("publication");
  assert.equal(state.draft.options.from_updated_date, null);
  assert.deepEqual(state.sourceChanges(), {
    enabled: true, cron: source.cron, options: { from_updated_date: null },
  });
});

test("source limits serialize zero or a positive integer and restoring defaults keeps the schedule", async () => {
  const state = makeWorkbench();
  globalThis.document = { getElementById: () => null };
  state.showDialog = () => {};
  const source = {
    id: "ecnu_faculty", label: "师资", enabled: true, cron: "20 3 * * 1",
    default_options: { max_units: 0, max_teachers_per_unit: 20 },
    options: { max_units: 9, max_teachers_per_unit: 0 },
    option_overrides: { max_units: 9, max_teachers_per_unit: 0 },
  };
  state.openSource(source);
  assert.equal(state.isSourceLimited("max_units"), true);
  state.setSourceLimit("max_units", false);
  assert.equal(state.sourceChanges().options.max_units, 0);
  state.setSourceLimit("max_teachers_per_unit", true);
  assert.equal(state.draft.options.max_teachers_per_unit, "");
  state.draft.options.max_teachers_per_unit = 30;
  assert.equal(state.sourceChanges().options.max_teachers_per_unit, 30);
  state.setSourceTime("05:45");
  state.draft.enabled = false;
  state.restoreSourceDefaults();
  assert.deepEqual(state.draft.options, source.default_options);
  assert.equal(state.isSourceLimited("max_units"), false);
  assert.equal(state.isSourceLimited("max_teachers_per_unit"), true);
  assert.deepEqual(state.sourceChanges(), { enabled: false, cron: "45 5 * * 1", options: {} });
  await state.$nextTick();
});

test("unit search reveals a matching descendant and clearing keeps the original collapsed tree", () => {
  const state = makeWorkbench();
  state.units = [
    { id: 1, parent_id: null, name: "华东师大", type: "学校" },
    { id: 2, parent_id: 1, name: "理工学部", type: "学部" },
    { id: 3, parent_id: 2, name: "计算机科学与技术学院", type: "学院" },
    { id: 4, parent_id: 1, name: "历史学系", type: "系" },
  ];
  state.selectedUnit = 3;
  state.toggleBranch(2);
  assert.deepEqual(state.filteredTree.map(unit => unit.id), [1, 2, 4]);
  state.unitQuery = " 计算机 ";
  assert.deepEqual(state.filteredTree.map(unit => unit.id), [1, 2, 3]);
  assert.deepEqual(state.activeUnitPath.map(unit => unit.id), [1, 2, 3]);
  state.unitQuery = "";
  assert.deepEqual(state.filteredTree.map(unit => unit.id), [1, 2, 4]);
  assert.deepEqual(state.collapsed, { 2: true });
});

test("unit collection labels ignore stale hints for independently collectable units", () => {
  const state = makeWorkbench();
  state.units = [
    { id: 1, parent_id: null, name: "经济与管理学部", enabled: true, faculty_url: "https://sem.ecnu.edu.cn/" },
    { id: 2, parent_id: 1, name: "公共管理学院", enabled: true, faculty_url: "https://spm.ecnu.edu.cn/", directory_hint: 1 },
    { id: 3, parent_id: 1, name: "统计学院", enabled: true, directory_hint: 1 },
    { id: 4, parent_id: 3, name: "统计研究中心", enabled: true, faculty_url: "https://stat.ecnu.edu.cn/" },
    { id: 5, parent_id: 1, name: "交叉研究平台", enabled: true, research_platform: true, directory_hint: 1 },
  ];
  const template = readFileSync(new URL("../app/static/index.html", import.meta.url), "utf8");
  assert.match(template, /v-else-if="unit\.directory_hint && !unitEligibility\.get\(unit\.id\)"[^>]*>由其他院系采集/);
  assert.doesNotMatch(template, /unitCollectionLabel[^\n]*可独立采集/);
  for (const id of [2, 3]) {
    state.selectedUnit = id;
    assert.equal(state.unitEligibility.get(id), true);
    assert.equal(state.directoryHint, undefined);
    assert.equal(state.unitCollectionLabel, "可独立采集");
  }
  state.units.find(unit => unit.id === 4).enabled = false;
  assert.equal(state.unitEligibility.get(3), false);
  assert.equal(state.directoryHint.id, 1);
  assert.equal(state.unitCollectionLabel, "师资由 经济与管理学部 采集");
  const pausedUnit = state.activeUnit;
  pausedUnit.enabled = false;
  assert.equal(state.directoryHint.id, 1);
  assert.equal(state.unitCollectionLabel, "已暂停采集");
  pausedUnit.enabled = true;
  assert.equal(state.unitCollectionLabel, "师资由 经济与管理学部 采集");
  state.selectedUnit = 5;
  assert.equal(state.unitCollectionLabel, "学者来自关联成果");
});

test("Excel confirmation sends the current preview plan and clears it after a conflict", async () => {
  const state = makeWorkbench();
  const requests = [];
  state.importPolicy = { can_preview: true, can_write: true };
  state.chooseImportFile(new File(["workbook fixture"], "sample.xlsx"));
  globalThis.fetch = async (_url, init) => {
    requests.push(Object.fromEntries(init.body));
    return requests.length === 1 ? json({ dry_run: true, errors: [], plan: "preview-plan" }) :
      new Response(JSON.stringify({ detail: "资料已变化，请重新预检" }), { status: 409 });
  };
  await state.submitImport(false);
  assert.equal(requests.length, 0);
  await state.submitImport(true);
  assert.equal(requests[0].expected_plan, undefined);
  await state.submitImport(false);
  assert.equal(requests[1].expected_plan, "preview-plan");
  assert.match(state.importError, /重新预检/);
  await state.submitImport(false);
  assert.equal(requests.length, 2);
});

test("ZIP preparation times out, releases the button and permits another attempt", async t => {
  const state = makeWorkbench();
  const controller = new AbortController();
  t.mock.method(AbortSignal, "timeout", () => controller.signal);
  let pending;
  globalThis.fetch = async (_, init) => {
    pending = init.signal;
    if (!pending) throw new Error("missing timeout");
    return new Promise((_, reject) => pending.addEventListener("abort", () => reject(pending.reason)));
  };
  const attempt = state.download("bundle");
  controller.abort(new DOMException("expired", "TimeoutError"));
  await attempt;
  assert.match(state.error, /ZIP.*超时/);
  assert.equal(state.downloading.export, false);
  globalThis.fetch = async () => Response.json({ detail: "请稍后重试" }, { status: 409 });
  await state.download("bundle");
  assert.equal(state.error, "请稍后重试");
});

test("download prevents duplicate requests and strict mode applies only to Excel and ZIP", async t => {
  const state = makeWorkbench();
  assert.equal(state.excelKind, "research");
  assert.equal(state.includeOriginals, true);
  Object.assign(state, { strictExport: true, exportReview: "approved", exportScope: "school" });
  const links = [];
  globalThis.document = { createElement: () => ({ click() { links.push(this.href); } }) };
  t.mock.method(globalThis, "setTimeout", callback => { callback(); });
  const requests = [];
  let reply;
  globalThis.fetch = url => new Promise(resolve => {
    requests.push(url);
    reply = () => resolve(url.includes("prepare=true") ? json({
      url: "/api/export/download/" + "a".repeat(32), filename: "交付文件", truncated: 0,
    }) : new Response("file"));
  });
  for (const path of ["xlsx", "bundle", "jsonl/papers"]) {
    const before = requests.length;
    const running = state.download(path);
    await state.download(path);
    assert.equal(state.downloading.export, true);
    assert.equal(requests.length, before + 1);
    reply();
    await running;
    assert.equal(state.downloading.export, false);
  }
  assert.deepEqual(requests, [
    "/api/export/xlsx?review=approved&kind=research&strict=true",
    "/api/export/bundle?review=approved&scope=school&include_originals=true&strict=true&prepare=true",
    "/api/export/jsonl/papers?review=approved&prepare=true",
  ]);
  assert.equal(links.length, 3);
  assert.match(links[0], /^blob:/);
  for (const link of links.slice(1)) assert.match(link, /^\/api\/export\/download\/[a-f0-9]{32}$/);
  assert.equal(state.error, "");
  state.includeOriginals = false;
  state.exportScope = "all";
  const lightweight = state.download("bundle");
  reply();
  await lightweight;
  assert.equal(requests.at(-1), "/api/export/bundle?review=approved&scope=all&include_originals=false&strict=true&prepare=true");
});

test("module assembly keeps fresh state and rejects conflicting data, methods and computed keys", () => {
  const firstState = workbench.data();
  const nextState = workbench.data();
  assert.deepEqual(firstState, nextState);
  assert.notEqual(firstState.sourceDrafts, nextState.sourceDrafts);
  assert.notEqual(firstState.related, nextState.related);
  const keys = [...Object.keys(firstState), ...Object.keys(workbench.computed), ...Object.keys(workbench.methods)];
  assert.equal(new Set(keys).size, keys.length);

  const conflict = {
    data: { data: () => ({ shared: true }) },
    computed: { computed: { shared() {} } },
    methods: { methods: { shared() {} } },
  };
  for (const [first, second] of [["data", "data"], ["computed", "computed"], ["methods", "methods"],
    ["data", "methods"], ["data", "computed"], ["computed", "methods"]]) {
    assert.throws(() => composeWorkbench({ alpha: conflict[first], beta: conflict[second] }).data(),
      /工作台绑定重复：shared（(?:alpha|beta)\.(?:data|computed|methods) \/ (?:alpha|beta)\.(?:data|computed|methods)）/);
  }
});
