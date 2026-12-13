# 华东师范大学 & 科技园 AI 知识库采集与整理工作台

在本机运行的资料采集、审核、编辑和导出工具。数据存入 SQLite。解析使用公开网页、OpenAlex 和规则提取。所有业务条目都可以手工维护。

## 目录结构

```text
app/
  main.py                FastAPI 页面、记录与任务接口
  db.py                  SQLite 表结构和事务
  schema.py              Excel 原始字段、顺序与填写提示
  store.py               业务记录、编号、字段锁和院系关系
  runner.py              采集任务、日志、游标与 APScheduler
  collectors/            统一 HTTP 入口与七个采集源
  enrich.py              本地成果补全及可选模型整理
  export.py              Excel、JSONL 与 ZIP 交付包导出
  importer.py            Excel 模板、预检与原子导入
  attachments.py         原件登记、下载、上传与文件存储
  demo.py                可重复载入的示例
  static/                Vue 3 单页工作台与本地资产
config/sources.yaml      入口、CSS 选择器、限量、超时和默认 Cron
scripts/probe_sources.py 联网检查真实页面与 API
cli.py                   独立运行入口
start.ps1                Windows 启动脚本
data/workbench.sqlite3   运行时生成的本地数据库
```

## 数据库设计

| 表 | 内容 |
|---|---|
| `org_units` | 学校、学部、书院、学院、系所和直属单位的父子关系。包含官网、教师目录入口、启用状态和人工维护标记。 |
| `crawl_sources` | 采集配置、Cron、最近完成时间、来源游标和已完成水位线。 |
| `crawl_runs`、`crawl_logs` | 每次采集的模式、触发方式、状态、增改跳过失败计数、耗时及明细。同一来源同时只运行一个任务。 |
| `raw_snapshots` | 公开 HTTP 响应、请求身份、内容哈希、响应类型及时间。原始内容以 gzip 存入同一个 SQLite 文件。 |
| `kb_services`、`kb_policies`、`kb_companies` | 园区服务文档、扶持政策、企业档案。文档章节、企业需求登记和年度经营数据在各自记录中保存为独立明细数组。 |
| `kb_faculty`、`kb_patents`、`kb_papers`、`kb_projects` | 四类科研记录。字段由统一字典维护，业务值保存在各表的 JSON 字段内。 |
| `paper_keys`、`paper_org_units` | 论文的 OpenAlex ID 与 DOI 别名索引，以及与多个院系的关联。 |
| `paper_faculty_links` | 论文与教师档案的双向关联，保存署名、来源和匹配依据。 |
| `patent_faculty_links` | 专利与教师档案的双向关联，保存发明人姓名、来源及消歧依据。 |
| `record_sequences`、`park_news_items` | 自动编号和已解析园区文章的内容指纹。 |
| `record_attachments`、`record_tombstones` | 逐记录的原件元数据和删除标记。原件按 SHA-256 去重，存到对应数据库的附件目录。记录删除后清理关联与原件引用，采集会跳过已删除的来源标识。 |

采集用公开来源标识和内容哈希判断新增、修改或跳过。人工编辑的字段从保存时就受保护，包括尚待审核的编辑。通过审核后仍可增量更新其他字段。空白来源字段缺少公开依据时可以留空。Excel 原表的红字没有被用作必填规则。

## Windows PowerShell 启动

在项目目录执行以下命令。需要 Python 3.10+。

```powershell
.\start.ps1
```

首次运行会创建 `.venv` 并安装依赖。打开 [本地工作台](http://127.0.0.1:8000/)。已有其他程序占用端口时可运行 `.\start.ps1 -Port 8001`。需要离线演示时使用 `.\start.ps1 -Seed`，示例条目带有“示例”标记。页面的 JS 与样式从本机加载。

可信局域网协作可运行 `.\start.ps1 -Lan`，同事用 `http://主机内网IP:8000/` 打开。脚本默认放行本机名和当前 IPv4，可提前设置 `KB_ALLOWED_HOSTS` 为逗号分隔的内网 IP 或域名，显式填写 `*` 可接受任意 Host。工作台没有用户登录隔离，局域网访问者有读写权限。写请求继续校验浏览器来源的协议、主机和端口。

手动安装和开发启动命令如下。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

在初次部署或页面改版后，可先探测结构。

```powershell
.\.venv\Scripts\python.exe scripts\probe_sources.py
.\.venv\Scripts\python.exe scripts\probe_sources.py --source ecnu_faculty
```

## CLI 与定时采集

```powershell
.\.venv\Scripts\python.exe cli.py run --source ecnu_faculty --max-units 3 --max-teachers-per-unit 5
.\.venv\Scripts\python.exe cli.py run-all --scope school --skip-recent-days 7
.\.venv\Scripts\python.exe cli.py run --source ecnu_openalex_papers --mode incremental --publication-year 2026 --max-papers 30
.\.venv\Scripts\python.exe cli.py run --source ecnu_science_park --mode incremental
.\.venv\Scripts\python.exe cli.py run --source ecnu_kjc_transfer --max-notices 20 --download-attachments
.\.venv\Scripts\python.exe cli.py run --source shanghai_policies --max-policies 15 --download-attachments
.\.venv\Scripts\python.exe cli.py run --source ecnu_faculty --unit-id 2 --max-teachers-per-unit 5
.\.venv\Scripts\python.exe cli.py run --source ecnu_faculty --supplement-only
.\.venv\Scripts\python.exe cli.py run --source ecnu_science_park --mode full --unlimited
.\.venv\Scripts\python.exe cli.py run --source ecnu_openalex_papers --max-papers 2 --dry-run
.\.venv\Scripts\python.exe cli.py run --source ecnu_science_park --replay-cache --download-attachments
.\.venv\Scripts\python.exe cli.py run --source ecnu_openalex_papers --replay-cache
.\.venv\Scripts\python.exe cli.py tombstones list --kind papers
.\.venv\Scripts\python.exe cli.py tombstones restore --kind papers --key openalex:W123
```

Web 定时默认关闭。在 **采集与调度 → 采集计划** 可以按来源打开自动采集，点击频率可设置每天或每周的北京时间，五段式 Cron 在高级设置中编辑。定时需要电脑和工作台服务运行。CLI 定时可独立运行，并复用同一个数据库和来源任务锁。

`run-all --scope school` 依次增量采集师资、论文和科技处公示。`--scope all` 还执行科技园、扶持政策和 Lens。单个来源失败或被占用时继续其余来源，JSON 汇总会标出对应状态。因配额截断且无失败时，汇总状态为 `partial`，退出码为 0。`--skip-recent-days 7` 跳过最近 7 天内成功解析并保存检查结果的师资主页，跳过的主页不占详情请求配额。值 `0` 关闭跳过，全量模式始终读取详情。旧快照和记录更新时间无法证明详情解析成功，升级后会陆续重新积累主页检查时间。首次迁移时会在数据库旁的 `backups/` 生成 SQLite 备份。

### Windows 任务计划

```powershell
.\scripts\manage_schedule.ps1 -Action Install -DryRun
.\scripts\manage_schedule.ps1 -Action Install -DailyAt '03:10' -WeeklyDay Sunday -WeeklyAt '04:30'
.\scripts\manage_schedule.ps1 -Action Status
.\scripts\manage_schedule.ps1 -Action Uninstall
```

时间使用 Windows 的本地时区。每日任务采用来源默认批次，周任务默认遍历全部启用师资目录，每院系人数不限，并跳过最近 7 天内已成功检查的教师主页。可用 `-WeeklyTeachersPerUnit N` 恢复采样。默认以当前 Windows 用户登录时运行。需要在注销后运行时，可用 `-Credential (Get-Credential)` 登记任务账户。每轮 JSON 摘要追加到 `data/logs/scheduled-YYYYMM.log`。

师资与 OpenAlex 增量运行会复用来源进度。科技园新闻、科技处公示、扶持政策和 Lens 默认取消抽样上限。科技处和政策在设置正数条数上限时使用 YAML 中的 `page_limit`，数量为 `0` 或选用 `--unlimited` 时每个栏目最多翻 100 页。OpenAlex 批次达到上限且还有结果时，任务显示“未完全完成”，下一次增量从保存的页进度继续。`--dry-run` 会实际发出公开请求并试解析，业务记录、水位线和原始快照均不落库。可用 `KB_DB_PATH`（Web 与 CLI）或 CLI 全局 `--db` 指向独立数据库。

师资按最近采集记录轮转，优先处理未采过的院系。论文批次大小可以随时调整，同一查询的页内进度会保留。新窗口按当前排序配置扫描，旧窗口排序冲突时重新开始当前查询。来源卡片分别显示最近完成的批次时间与匹配当前配置的扫描窗口。「中止任务」会在下一个取消检查点生效，已保存的记录和采集进度可用于续跑。

按年份采集论文时，每个查询窗口独立保留进度。例如 `cli.py run --source ecnu_openalex_papers --publication-year 2026 --max-papers 60` 按年份继续扫描。院系还可以保存校内 `ecnu.edu.cn` 及其子域的公开 HTTP 或 HTTPS 教师目录。自定义目录用通用链接规则尝试采集。选择 `--max-units 0 --max-teachers-per-unit 1` 可对全部启用目录各抽样一人。

师资、OpenAlex、Lens Scholar、Lens Patent、科技园、科技处公示和扶持政策均支持 `--replay-cache`。科技处、扶持政策和 Lens 重解析时完全离线。OpenAlex 和科技园可在重解析时启用 `--download-attachments` 补下载支持的原件。科技处和扶持政策在正常采集时默认下载公开直链原件。

园区新闻达到条数或页数配额时记录为部分完成，增量任务从保存的位置继续。来源配置只保存覆盖值，点击「恢复默认采集参数」并保存可重新继承 YAML。普通联网采集按 `http.source_hosts` 校验每次请求，校内私网依据同节的例外配置开放。

学校来源有记录或有效证据变动时，Web、内置定时和 CLI 共用科研关联刷新。采集源页面会单独显示刷新状态，失败可重试。关联依次计算论文和专利，在写事务内核对输入版本后保存差异。CLI 单来源采集的派生刷新失败会返回失败退出码，已采集的记录仍会保留。本地 CLI 采集试跑与 Excel 预检使用临时库，存在工作库时使用它的 SQLite 一致副本。

### Lens 授权专利

登录 Lens.org，在 `API & Data` 页面申请 Patent API。个人可申请非商业、有限学术用途试用，获批后有效期为 14 天。长期自动采集需通过机构订阅。获批后在 `Your Active Access` 生成 Token。[Lens Patent API 申请指南](https://support.lens.org/knowledge-base/lens-patent-and-scholar-api/) · [Lens API 使用条款](https://about.lens.org/lens-api-terms-of-use/)

通过运行工作台或 CLI 的进程环境设置 `LENS_API_TOKEN`。继承此环境的进程可以采集，快照与日志只保存业务信息。默认按华师大中英文申请人名称检索中国授权及 Lens 标识为已授权的 PCT 记录。可在 `config/sources.yaml` 调整 `applicants` 和 `jurisdictions`。批次按公开日期保存进度，专利号与科技处公示共享去重入口。学校定时批次继续运行现有的三个来源，`run-all --scope all` 包含 Lens。[Lens API 入门](https://docs.api.lens.org/getting-started.html) · [专利查询](https://docs.api.lens.org/request-patent.html)

Windows 工作台、CLI 和探测脚本也可读取当前 Windows 用户以 DPAPI 加密保存在 `%LOCALAPPDATA%/ECNUWorkbench/lens-api-token.dpapi` 的凭据。显式设置的 `LENS_API_TOKEN` 优先。换 Windows 用户运行时需单独配置凭据。

Lens Scholar 补充源使用同一凭据，账户需开通 Scholar API。它按 DOI 为库内论文补空白摘要，并核对华东师大作者署名，收录有 DOI、摘要和刊会信息的漏采期刊及会议论文。默认核对 2024 年至今，学校日常定时任务继续使用 OpenAlex。

`run-all --scope school`（或 `--scope all`）结束后离线刷新论文和专利的教师关联，并对未锁定的空白院系做反推。JSON 日志的 `paper_faculty` 和 `patent_faculty` 各自记录新增关联数 `added` 和回填院系数 `affiliations.filled`。单个来源失败时仍可刷新已入库数据。主动中止批次时跳过刷新。

单独采集论文或教师时，可用下列命令手动刷新。打开教师或论文的详情即可查阅关联记录及匹配依据。

知网手工题录也纳入离线关联。有署名院系时按院系内唯一中文姓名匹配。无署名院系时，需有至少两位同院系同篇作者与候选教师的既有合作记录作佐证。刷新时也会将已核实教师在论文中的署名统一为档案里的中文名，保留合作者原名和手工锁。OpenAlex 和 Lens 仍使用原始快照建立关联。

Lens 专利的院系由离线关联依据论文、研究领域和合作证据回填。核查单件专利时，可向 `link-faculty-patents` 传入 `--patent-code P001`，多个编号可重复传入。

```powershell
.\.venv\Scripts\python.exe cli.py link-faculty-papers --dry-run
.\.venv\Scripts\python.exe cli.py link-faculty-papers
.\.venv\Scripts\python.exe cli.py link-faculty-patents --dry-run
.\.venv\Scripts\python.exe cli.py link-faculty-patents
```

```powershell
.\.venv\Scripts\python.exe scripts\probe_sources.py --source ecnu_lens_scholar
.\.venv\Scripts\python.exe cli.py run --source ecnu_lens_scholar --publication-year 2026
.\.venv\Scripts\python.exe cli.py run --source ecnu_lens_scholar --replay-cache
```

```powershell
$token = Read-Host 'Lens Patent API Token' -AsSecureString
$env:LENS_API_TOKEN = [PSCredential]::new('lens', $token).GetNetworkCredential().Password
.\.venv\Scripts\python.exe scripts\probe_sources.py --source ecnu_lens_patents
.\.venv\Scripts\python.exe cli.py run --source ecnu_lens_patents --max-patents 100 --publication-year 2026 --sort-order desc
.\.venv\Scripts\python.exe cli.py run --source ecnu_lens_patents --replay-cache
```

`tombstones list` 查看已删除记录的拦截键。`tombstones restore` 解除指定身份的拦截，随后可重新采集。已经成组登记的 DOI 和 OpenAlex ID 会同时解除。旧版独立登记的键可逐项解除。

### 来源与边界

- 师资结构以学校院系设置与教师主页系统为底，哲学系用静态名录，经济与管理学院与智能交互学院用各自官网调用的公开名录接口。公共管理学院同时覆盖行政管理系、公共政策系及劳动与社会保障系。论文关联来自署名单位，证据不足的记录可在工作台补录院系。[华东师大院系设置](https://www.ecnu.edu.cn/wzcd/xxgk/yxsz.htm) · [教师个人主页](https://faculty.ecnu.edu.cn/_s2/bmlb/list.psp)
- [OpenAlex 机构记录](https://api.openalex.org/institutions/I66867065)对应 East China Normal University。免费策略基于发表日期的重叠窗口，可通过设置发表年份进行历史回补。无密钥时可用普通分页，受 10,000 条边界与免费请求额度约束。设置 `OPENALEX_API_KEY` 可使用免费密钥的游标分页，`OPENALEX_MAILTO` 可选。选择更新日期策略或传 `--from-updated-date YYYY-MM-DD` 会尝试使用 Daily Sync 过滤，OpenAlex 拒绝时会写日志并转为免费窗口。免费窗口只覆盖配置的重叠区间，较早论文的元数据变动需通过历史回补发现。[OpenAlex 分页与认证](https://help.openalex.org/api/authentication/) · [Daily Sync](https://help.openalex.org/access/sync/)
- 科技园服务保留正文、章节与公开图片。企业技术特色要求报道中有明确的主营表述，培训通知的活动描述留在原文。[科技园官网](https://kjy.ecnu.edu.cn/)
- 科技处公示同步填充专利和学院项目。专利号优先去重，原文未披露号码时使用规范化专利名。正文没有学院时，用本地唯一同名师资关联，归属不明确的留待审核。跳转到身份认证的公示跳过。[科技处信息公示](https://kjc.ecnu.edu.cn/tgzh/list.htm)
- 扶持政策来自科技园的政策和申报公告。按公开的申报截止日标注有效性，截止日缺乏明确依据时留空。原文 HTML 自动保存，公开 PDF/Word 直链进入附件归档。二维码或小程序给出的附件线索随原文和政策附件字段保留。市科委、普陀区政府与上海市政府候选网页在直连探测时返回 HTTP 403。[园区政策栏目](https://kjy.ecnu.edu.cn/47074/list.htm) · [园区信息公告](https://kjy.ecnu.edu.cn/47068/list.htm)

## 师资画像补全

师资表按单位范围和画像状态筛选。「空壳」指职称、联系邮箱、研究方向关键词、研究方向详述和代表性成果全部留空。可按有无已关联论文或专利再筛一层。

```powershell
.\.venv\Scripts\python.exe cli.py enrich --bare-only --dry-run
.\.venv\Scripts\python.exe cli.py enrich --bare-only --mode offline
.\.venv\Scripts\python.exe cli.py enrich --kind papers --mode llm --limit 10 --dry-run
```

离线模式无需 API Key，从可信关联论文和专利补齐空白的研究方向关键词、详述和代表性成果。重复传 `--id` 可指定记录。已有值和人工锁均保留。仅凭校内同名建立的论文关联不参与补全。

师资关键词的模型提取使用官方 DeepSeek Flash 非思考模式。凭据优先用 `DEEPSEEK_API_KEY`，也可沿用配有官方地址及 `LLM_MODEL=deepseek-flash` 的 `LLM_API_KEY`。实时采集在关键词为空或公开详述变化时提交脱敏后的华东师大公开详述。临时限流、服务错误或超时会短退避重试一次，连续 3 位教师提取失败才暂停本轮模型调用，采集继续。

`enrich --kind faculty --mode llm` 补齐未锁定的空关键词，优先用官网公开详述。详述为空或只有离线模板时，仅发送最多 18 项可信成果的标题和技术领域关键词，提取 3 至 5 个有原文引文支持的术语。两种来源分别记入未锁定的备注。证据不足或模型返回空时保留原值。若只使用离线模板但缺少关键词，可按 `--id` 指定记录，`--bare-only` 只匹配各画像字段全空的记录。

通用模型补全详述或整理论文核心问题仍使用 `LLM_API_BASE`、`LLM_API_KEY`、`LLM_MODEL`。模型模式每批最多 50 条。

已有、已核验的模型批次可通过以下命令预检及回写。目录中须有 `inputs.jsonl`、`results.jsonl` 和 `summary.json`。正式回写只修改关键词和更新时间，写前自动生成一致备份，保护人工锁和批次生成后改动过的记录。

```powershell
.\.venv\Scripts\python.exe cli.py backfill-faculty-keywords --model-results "<模型批次目录>" --dry-run
.\.venv\Scripts\python.exe cli.py --db data/workbench.sqlite3 backfill-faculty-keywords --model-results "<模型批次目录>"
```

首次上线的模型选型、正式回填与核验记录见 [师资关键词 DeepSeek 上线验收报告](师资关键词DeepSeek上线验收报告.md)。其他阶段报告见 [历史归档](docs/archive/)。

外部模型服务须使用 HTTPS。连接本机模型时可为回环端点配置 HTTP。

使用 DeepSeek 官方 API 和 `deepseek-flash` 整理论文时，推理强度默认 `low`。可在启动工作台或运行 CLI 前设置 `LLM_PAPER_REASONING_EFFORT=high`。在 PowerShell 中使用 `$env:LLM_PAPER_REASONING_EFFORT = 'high'`。

工作台后端的 `POST /api/enrich/faculty` 和 `POST /api/enrich/papers` 接受 JSON，字段包括 `ids`、`limit`、`mode`、`bare_only` 和 `dry_run`。默认预览，传 `dry_run: false` 执行写入。师资回填保留职称、邮箱、人工锁与审核状态。

OpenAlex 历史采集可逐年指定，如 `run --source ecnu_openalex_papers --sync-strategy publication --publication-year 2023 --max-papers 200`。指定年份与日常发表窗口分开保存游标。

### 教师主页栏目修复

采集时由 `app/collectors/faculty.py` 定位网页栏目，`app/faculty_sections.py` 按段落辨别研究方向、成果、履历、课程、招生与联系方式。明确的后续栏目可恢复提取。研究方向和成果均保留来源文字，不调用外部模型。列表按原文保存，不等同于论文入库或教师署名确认。

历史修复使用 `scripts/repair_faculty_sections.py`，默认离线只读预检。可用 `--db` 指定其他数据库。脚本按当前入库文本筛选候选，只对候选读取本地 HTML 原件。跳过人工锁定、非待审核、缺少原件证据、会清空字段或再次运行仍有变化的记录。报告中的 `skipped` 是被拦截的候选，未命中规则的记录仍可能需要抽查。

```powershell
$plan = .\.venv\Scripts\python.exe -B scripts/repair_faculty_sections.py | ConvertFrom-Json
$plan | ConvertTo-Json -Depth 4
# 核对字段与编号后，用同一次预览产生的版本提交
.\.venv\Scripts\python.exe -B scripts/repair_faculty_sections.py --apply $plan.token
```

提交前生成 SQLite 备份。写入事务内再次校验记录版本、审核状态、锁和原件摘要，发生冲突则整批回滚。变更研究方向时保留现有关键词，把未锁定的关键词标记为待更新。整批变更只请求一次科研关联刷新，服务运行时可通过 `/api/research-refresh` 查询进度。

## 教师主页成果补采预检

对第二轮的 full.csv，可运行 `python -m scripts.faculty_cn_preview full.csv verified.sqlite3 queue.csv`。脚本只读打开数据库，将未命中引文按题名、刊名、年、期合并，输出带原文的人工核对表。署名仅按引文中的明确作者提取，空缺不自动填入主页教师。该脚本全程离线。联网定位《地理学报》由 `collect_faculty_publications.py` 和 `faculty_cn_batch.py` 提供。

使用 `python -m scripts.faculty_cn_batch plan --db <临时库> --out <新目录> --cache <缓存目录>` 生成离线计划，可追加 `--source full.csv` 或 `--faculty-id 435`。只有显式运行 `python -m scripts.faculty_cn_batch fetch --tasks <官网任务.csv> --cache <缓存目录> --limit 10` 才会请求官网，完成后可指定新输出目录重新运行 plan 核对缓存。

使用 `--dblp <本地dblp.xml.gz路径>` 可先从 [DBLP 官方快照](https://dblp.org/xml/dblp.xml.gz) 查计算机期刊和会议。每次运行流式扫描一次，建议将多个师资编号合并查询。脚本也能根据《探索与争鸣》的年份、期号读取期刊目录。目录和 DBLP 都沿用题名、年份与教师署名核对规则。批量试验范围和复核结果见[第二轮补采报告](教师主页成果第二轮补采报告.md)。

可选参数 `--europe-pmc` 在常规来源未确认时，使用英文题名片段查询 Europe PMC 的 PubMed 记录。只处理含年份且无 DOI 的引文，候选仍需通过完整题名、教师署名和年份核对。接口超时转人工复核。

`scripts/collect_faculty_publications.py` 按师资编号读取档案里的「代表性成果」，拆成文献条目后先查本地论文库。库内缺失的条目使用 Crossref 书目检索和 OpenAlex 题名检索，并按引文刊名、卷期或页码查询已接入的期刊目录。当前支持《华东师范大学学报（自然科学版）》《软件学报》和《计算机应用》。脚本以只读方式打开数据库，输出主页引文、候选题录、核对依据和处理状态。

```powershell
.\.venv\Scripts\python.exe -B scripts/collect_faculty_publications.py --db $auditDb --faculty-id 435 `
    --author-alias '435=Haisheng Li' `
    --output "$env:TEMP/faculty-publications-435.json"
```

`$auditDb` 指向待预检的工作台 SQLite 文件。`--faculty-id`、`--author-alias` 和 `--publisher-url` 可重复指定。已核实的外文署名用于核对作者，已知的期刊题录页可为没有 DOI 的条目提供原始来源。`ready` 表示外部题录通过基本核对，`existing` 表示库内已有候选待关联，`review` 表示仍需复核。标识冲突、人工排除和题录差异均可从结果中核对。

会议论文保留正式出版年，可以用匹配的会议名称和会议年核对主页引文。英文题名相差一个字符时，只有 DOI 题录的作者名单、会议、年份和起止页均能核对，才把条目标为 `ready`。

## Excel 批量导入

批量入库当前默认封存。工作台和 CLI 可预检，预检结果不会保存到工作库。需要恢复写入时，在启动工作台或运行导入命令的终端显式设置 `KB_ENABLE_EXCEL_IMPORT_WRITES=1`。PowerShell 可用 `$env:KB_ENABLE_EXCEL_IMPORT_WRITES = '1'`。

工作台「导入与导出」可下载含七张独立工作表的空白模板，也可直接上传单库或多表工作簿。旧版「科研成果库」单 Sheet 的纵向分区仍可回导。师资导出中的「所属学院/系」保留档案里的原始文字，「关联院系」用于读取和更新工作台中的归属，留空保留原关联。旧表仅有「所属学院/系」时，可用它为新建记录匹配院系。科研成果可在表头右侧加「院系」列。老师的内部联络手机号可填在备注。

先预检文件，界面显示预计新增、更新、跳过、匹配目标、覆盖字段及校验问题。确认导入时，工作台在写事务内核对预检时的工作簿、选项和目标版本。其间如有变化，请重新预检。有错误时整批回滚。显式新编号不会仅按同名覆盖旧档。编号与已有 DOI 或专利号冲突时，请核对已有档案编号。

空白单元格保留已有字段。章节按章节名称匹配，缺少名称时可用章节标题。企业需求和经营明细分别按需求标题和年度匹配。已有组中追加明细时，在该行「明细操作」填「新增」加组名。要整组替换或清空时，填写「替换章节」「替换需求登记」或「替换年度经营数据」。预检会列出将移除的明细及字段。新增记录保护已填写字段，回导已有记录时保留既有锁并锁定实际改动的字段。论文的「院系」列可用多行补充关联。已有审核状态默认保留，勾选「同时更改已有记录的审核状态」或使用 `--overwrite-review` 可以覆盖。要回导较长的文本，可开启严格导出模式检查单元格容量。

额外的辅助列会按工作表提示并跳过。日期支持完整的年、月、日，兼容斜杠、点号和中文年月日。外部编号可用最多 64 位字母、数字、连字符和下划线。同一本工作簿最多导入 250,000 条非空数据行，上传与解压上限分别为 25 MiB 和 150 MiB。

```powershell
.\.venv\Scripts\python.exe cli.py import --file '.\内部台账.xlsx' --dry-run
.\.venv\Scripts\python.exe cli.py import --file '.\内部台账.xlsx' --review-status pending
```

## 导出结构

知识库各类别的「导出筛选结果」按已应用的搜索、审核和专属筛选导出全部匹配记录。论文可以按核心问题筛选为已填、待提取或无摘要。待提取指核心问题为空且有技术摘要。模型整理结束后，可在「看本次结果」对照最多三篇成功写入的论文摘要和提取结果。

Excel 按单库导出，文件名带当日日期。科研成果库按「师资信息」「专利清单」「论文数据」「学院项目」拆为四张工作表。每张表首行直接列出原有字段，师资表末尾为「关联院系」。园区服务按章节展开，企业需求与年度经营明细分别展开。导出可按审核状态筛选。JSONL 保留章节和企业明细数组。

`GET /api/export/xlsx?kind=patents` 导出仅含「专利清单」的工作簿。旧脚本的 `kind=all` 仍可获取一份包含七张独立工作表的工作簿。与库中原文对应的未改动截断文本回导后会保留完整值。

全库 ZIP 包含企业、政策、科研成果及园区服务四份独立 Excel。默认附带分类原件、UTF-8 BOM 的 `manifest.csv` 和机器可读的 `manifest.json`。取消勾选「包含归档原件与附件」或传 `include_originals=false` 可下载轻量包。两种包在 Excel 文本截断时均附带 `完整记录.jsonl`。严格模式遇到超长文本时停止导出。

在工作台导出 ZIP 或 JSONL 时，生成完成后由浏览器下载管理器接收文件。生成失败或 Excel 文本截断的提示仍显示在工作台。

学校侧 ZIP 包含四张表的科研成果库。默认交付包另带 `院系与采集覆盖.csv` 和 `论文院系关联.csv`。轻量学校侧 ZIP 保留工作簿，以及有截断时的完整记录。覆盖清单按节点统计直接关联的师资、论文、专利和学院项目，支持按审核状态筛选。

论文院系清单会标出署名依据、人工确定、师资关联推断或待核来源。关联重算会替换或撤回推断归属。旧库中无法可靠判明来源的归属会保留供核对，专利匹配不会以这类归属建立新的身份关系。可在旧库上用科研关系命令的 `--dry-run` 预览，迁移通过临时副本执行。

编辑已有记录后可在「关联原件」区上传或预览文件。上传论文、专利和政策原件会回填文件名称。原件单文件上限为 50 MiB。自动下载限公开链接及配置中的域名，其他链接和获取失败状态会出现在清单中。默认数据库的文件保存在 `data/attachments`，做完整备份时同时备份数据库和原件目录。

维护前先备份 SQLite 工作库。已经核对为同一人的教师可用 `python cli.py faculty-merge --group ID,ID --dry-run` 预览主记录，以及旧主页、原件和科研关联的迁移。确认后去掉 `--dry-run` 执行，可用多个 `--group` 一次合并。

跨院系档案用 `python cli.py faculty-identity candidates` 列出同名同邮箱候选。人工核对后执行 `python cli.py faculty-identity confirm --group ID,ID`。共同身份保留各自院系、主页和档案，可在科研关联刷新后从各档案查看共有成果。用 `python cli.py faculty-identity detach ID` 撤销指定档案的共同身份。

使用 `python cli.py cleanup --dry-run` 预检旧快照和孤儿原件。默认保留每个请求最后一次成功的快照，只有失败响应的请求保留最新一份。可用 `--keep-snapshots 2` 多留一个版本。采集结束后可运行 `python cli.py cleanup --vacuum` 执行清理和 SQLite 压缩。

裁剪 OpenAlex 和 Lens Scholar 快照前，维护会按论文标识保留关联重算所需的作者资料。DOI URL 与对应裸 DOI 共用查找规则，迁移发现归一化后指向不同论文的标识会登记为冲突，留待人工校正。

附件支持白名单内的 HTTP、HTTPS 及站点显式端口。`attachments.private_dns_hosts` 默认允许华东师大、上海市科委和普陀区政府域名使用 DNS 返回的 RFC 1918 地址或 IPv6 ULA。用 `attachments.private_host_networks` 可为精确主机指定网段，也可用空列表关闭其私网访问。每次重定向独立校验域名和地址，HTTPS 继续校验证书。回环、未指定、链路本地和组播地址仍会拦截。普通采集默认直连并逐跳校验来源白名单，同时兼容本机 TUN 代理的 Fake-IP 网段（`198.18.0.0/15`）；若需通过显式 HTTP 代理访问外部来源（如 OpenAlex、Lens），可设置环境变量 `KB_HTTP_PROXY`（如 `http://127.0.0.1:7890`）或 `KB_USE_ENV_PROXY=1`，来源域名与重定向限制仍照常生效。

删除记录时可勾选「删除时允许后续重采」。在知识库的「重采拦截」中可解除已有拦截，下次采集时可重新入库。

中文搜索目前按包含关系匹配。数据量增大后可基于实际查询耗时评估 FTS5 trigram 索引，迁移时需保留一到两个汉字的检索行为。

## 回归检查

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node --test tests/test_workbench_interactions.mjs
```

Python 回归覆盖后端和数据库。Node 回归使用本地 JavaScript 测试交互逻辑。

日志布局与键盘回归可使用本机 Chromium。将 `KB_TEST_BROWSER` 设为浏览器可执行文件的路径，再运行 `node --test tests/test_workbench_browser.mjs`。测试仅连接本机的模拟接口。

## 论文科学记法恢复与科研关联刷新

先显式指定目标库及清洗前备份，分别预览论文文本差异与派生关联变化。这两个预览在系统临时副本上运行。

```powershell
$auditDb = 'D:\JIANXI\data\workbench.sqlite3'
$auditEvidence = 'D:\JIANXI\data\backups\before-school-data-cleanup-workbench-20261203-033427-508902Z.sqlite3'
.\.venv\Scripts\python.exe -B cli.py --db $auditDb recover-paper-notation --backup $auditEvidence --dry-run
.\.venv\Scripts\python.exe -B cli.py --db $auditDb refresh-research --dry-run
```

核对差异并等采集结束后，可把对应命令的 `--dry-run` 换成 `--apply`。科学记法恢复仅修改与旧清洗结果完全一致且未锁的字段，写入前另存一致备份。刷新会重算论文、专利与师资的派生关联，并保留人工关联裁决。
