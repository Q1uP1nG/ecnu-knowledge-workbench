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
| `policy_keys` | 政策来源网址、同一官方文章标识、本文文号和一致正文的别名索引，防止跨栏目和转载重复入库。已有标识指向多条旧记录时报告冲突，不自动合并。 |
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
.\.venv\Scripts\python.exe cli.py run --source shanghai_policies --replay-cache --download-cached-attachments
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

师资与 OpenAlex 增量运行会复用来源进度。科技园新闻、科技处公示、扶持政策和 Lens 默认取消抽样上限。科技处和政策在设置正数条数上限时使用 YAML 中的 `page_limit`，数量为 `0` 或选用 `--unlimited` 时使用 `full_page_limit`（科技处未配置时默认 15 页，扶持政策当前配置 10 页）；达到页数上限且仍有后续页面时标为部分完成，不代表全部历史政策均已覆盖。OpenAlex 批次达到上限且还有结果时，任务显示“未完全完成”，下一次增量从保存的页进度继续。`--dry-run` 会实际发出公开请求并试解析，业务记录、水位线和原始快照均不落库。可用 `KB_DB_PATH`（Web 与 CLI）或 CLI 全局 `--db` 指向独立数据库。

师资按最近采集记录轮转，优先处理未采过的院系。论文批次大小可以随时调整，同一查询的页内进度会保留。新窗口按当前排序配置扫描，旧窗口排序冲突时重新开始当前查询。来源卡片分别显示最近完成的批次时间与匹配当前配置的扫描窗口。「中止任务」会在下一个取消检查点生效，已保存的记录和采集进度可用于续跑。

按年份采集论文时，每个查询窗口独立保留进度。例如 `cli.py run --source ecnu_openalex_papers --publication-year 2026 --max-papers 60` 按年份继续扫描。院系还可以保存校内 `ecnu.edu.cn` 及其子域的公开 HTTP 或 HTTPS 教师目录。自定义目录用通用链接规则尝试采集。选择 `--max-units 0 --max-teachers-per-unit 1` 可对全部启用目录各抽样一人。

师资、OpenAlex、Lens Scholar、Lens Patent、科技园、科技处公示和扶持政策均支持 `--replay-cache`。科技处、扶持政策和 Lens 默认离线重解析。扶持政策可在重解析时加 `--download-cached-attachments`，从已有快照识别附件地址并联网补下载尚未归档的公开文件。OpenAlex 和科技园可在重解析时启用 `--download-attachments` 补下载支持的原件。科技处和扶持政策在正常采集时默认下载公开直链原件。

园区新闻达到条数或页数配额时记录为部分完成，增量任务从保存的位置继续。来源配置只保存覆盖值，点击「恢复默认采集参数」并保存可重新继承 YAML。普通联网采集按 `http.source_hosts` 校验每次请求，校内私网依据同节的例外配置开放。

学校来源有记录或有效证据变动时，Web、内置定时和 CLI 共用科研关联刷新。采集源页面会单独显示刷新状态，失败可重试。关联依次计算论文和专利，在写事务内核对输入版本后保存差异。CLI 单来源采集的派生刷新失败会返回失败退出码，已采集的记录仍会保留。本地 CLI 采集试跑与 Excel 预检使用临时库，存在工作库时使用它的 SQLite 一致副本。

### 不依赖 Lens 的科研采集

工作台重启后可以分别调度各来源。原有 `run-all --scope school` 保持不变。执行下面的科研批次会更新业务库，处理 OpenAlex、Crossref、科技处公示，再合并专利线索。这个批次不调用 Lens。图书馆和 OPS 仅在工作台开启对应自动采集后加入批次。

```powershell
.\.venv\Scripts\python.exe cli.py run-all --scope research
```

`--scope all` 中 Lens、图书馆和 OPS 也按开关参与。未启用显示 skipped，已启用但失败会保留单源错误，批次显示 partial。必需源失败仍会返回非零退出码。单独运行来源不受开关限制。工作台采集计划会提示最近一次失败或部分完成。

* 论文以 OpenAlex 为主。Crossref 每批默认查询 200 个缺摘要 DOI，按稳定散列顺序轮转，仅更新精确匹配且未锁定的空白摘要。不会创建新论文或替换原来源。已有数据的两轮百条抽样没有补到摘要，实际收益应按更新数评估。
* OPS 需要在 [EPO 开发者平台](https://developers.epo.org/node/961) 注册应用，在工作台进程环境设置 `EPO_CONSUMER_KEY` 和 `EPO_CONSUMER_SECRET`。增量回查 14 天，全量默认回查 365 天。可用 `--from-date YYYY-MM-DD` 指定起点，指定日期的任务不会推进增量进度。未使用真实凭据完成在线验收，首次启用前建议先试查。
* 从国知局或其他获授权渠道导出的清单，转为 UTF-8 CSV 放入 `data/patent-discovery/grant-inbox/`。推荐表头为 `授权公告号,专利权人,专利名称,发明人`，前两列必填。多权利人用分号或顿号分隔。仅提取含完整校名的中国 B、U、S 授权公告号。当前未接入国知局自动下载。
* 专利线索合并任务会重读教师主页、图书馆和 OPS 的历次成功落盘证据及公告清单，按当前库重新排除已入库和被拦截号码。结果见 `data/patent-discovery/pool/<时间戳>/` 下的 review.csv、queue.jsonl、evidence.jsonl 和 summary.json。历史线索会保留，待查数量不能当作新增授权数。后续按公告号、法律状态、当前权利人和佐证单独核验。合并任务不直接写专利库。

```powershell
# 单独试跑，临时库验证
.\.venv\Scripts\python.exe cli.py run --source ecnu_crossref --max-papers 20 --dry-run
.\.venv\Scripts\python.exe cli.py run --source ecnu_ops_patents --dry-run
.\.venv\Scripts\python.exe cli.py run --source ecnu_patent_pool --dry-run
```

### Lens 授权专利

登录 Lens.org，在 `API & Data` 页面申请 Patent API。个人可申请非商业、有限学术用途试用，获批后有效期为 14 天。长期自动采集需通过机构订阅。获批后在 `Your Active Access` 生成 Token。[Lens Patent API 申请指南](https://support.lens.org/knowledge-base/lens-patent-and-scholar-api/) · [Lens API 使用条款](https://about.lens.org/lens-api-terms-of-use/)

通过运行工作台或 CLI 的进程环境设置 `LENS_API_TOKEN`。继承此环境的进程可以采集，快照与日志只保存业务信息。默认按华师大中英文申请人名称检索中国授权及 Lens 标识为已授权的 PCT 记录。可在 `config/sources.yaml` 调整 `applicants` 和 `jurisdictions`。批次按公开日期保存进度，专利号与科技处公示共享去重入口。学校定时批次继续运行现有的三个来源，`run-all --scope all` 只运行已启用的 Lens 来源。[Lens API 入门](https://docs.api.lens.org/getting-started.html) · [专利查询](https://docs.api.lens.org/request-patent.html)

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
- 扶持政策来自科技园的政策和申报公告。申报截止日与政策实施、有效期限分开解析，缺乏依据时留空，不按标题年份推测日期或默认有效。到期条目继续入库并标注“结束”，重采时更新未被人工锁定的字段。培训报道、获奖新闻、立项结果、征求意见稿和纯废止公告不进入扶持政策库；资助力度保留支持条款，排除营收和研发投入门槛、拨款总额及整改期限。支持对象优先保留对象、适用或申报范围的原文，不从评审专家和园区介绍推测。发布部门优先读取落款和明确的发文主体；无法确认时留空。文号只采本文标识，不把引用文件的文号填作来源。只提供图片或附件正文的页面初始标注“待补全文”，归档后继续解析附件或进行 OCR。原文 HTML 自动保存，公开 PDF/Word 直链进入附件归档。二维码或小程序给出的附件线索随原文和政策附件字段保留。[园区政策栏目](https://kjy.ecnu.edu.cn/47074/list.htm) · [园区信息公告](https://kjy.ecnu.edu.cn/47068/list.htm)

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

扶持政策列表、详情和新导出按上海日期计算「申报状态」。有完整日期的批次显示「未开始」「申报中」或「已截止」。只有截止日且日期未过时显示「未截止」，明确长期受理时显示「长期受理」。赛事官网只明确显示报名已结束时，状态显示「已截止」，截止日期留空。依据不足时显示「待确认」。截止当日计入申报期，具体截止时刻以原文为准。导出文件保留导出时的状态，刷新工作台可查看当天状态。旧记录可通过采集运行页的「重解析快照」补提取原文中明确的申报开始时间。

要把政策信息和对应的原件一起交付，在导出中心选择「ZIP 交付包」和「仅扶持政策」，勾选「包含归档原件与附件」。解压后打开包内 Excel，单击政策行末的「查看原件与附件」，在索引中打开同一记录编号下的原文和附件。正文图片、图片附件及 OCR 核对稿仅保留在工作台的关联原件中。文件按记录编号存放在 `attachments/扶持政策知识库/`，同名政策也可区分。未归档或仅能通过小程序、二维码获取的文件会标明状态，并保留可用的原始入口。移动交付包时，请保留工作簿与 `attachments/` 的相对位置。

论文院系清单会标出署名依据、人工确定、师资关联推断或待核来源。关联重算会替换或撤回推断归属。旧库中无法可靠判明来源的归属会保留供核对，专利匹配不会以这类归属建立新的身份关系。可在旧库上用科研关系命令的 `--dry-run` 预览，迁移通过临时副本执行。

编辑已有记录后可在「关联原件」区上传或预览文件。上传论文、专利和政策原件会回填文件名称。原件单文件上限为 50 MiB。自动下载限公开链接及配置中的域名，其他链接和获取失败状态会出现在清单中。默认数据库的文件保存在 `data/attachments`，做完整备份时同时备份数据库和原件目录。

维护前先备份 SQLite 工作库。已经核对为同一人的教师可用 `python cli.py faculty-merge --group ID,ID --dry-run` 预览主记录，以及旧主页、原件和科研关联的迁移。确认后去掉 `--dry-run` 执行，可用多个 `--group` 一次合并。

跨院系档案用 `python cli.py faculty-identity candidates` 列出同名同邮箱候选。人工核对后执行 `python cli.py faculty-identity confirm --group ID,ID`。共同身份保留各自院系、主页和档案，可在科研关联刷新后从各档案查看共有成果。用 `python cli.py faculty-identity detach ID` 撤销指定档案的共同身份。

使用 `python cli.py cleanup --dry-run` 预检旧快照和孤儿原件。默认保留每个请求最后一次成功的快照，只有失败响应的请求保留最新一份。可用 `--keep-snapshots 2` 多留一个版本。采集结束后可运行 `python cli.py cleanup --vacuum` 执行清理和 SQLite 压缩。

裁剪 OpenAlex 和 Lens Scholar 快照前，维护会按论文标识保留关联重算所需的作者资料。DOI URL 与对应裸 DOI 共用查找规则，迁移发现归一化后指向不同论文的标识会登记为冲突，留待人工校正。

附件支持白名单内的 HTTP、HTTPS 及站点显式端口。`attachments.private_dns_hosts` 默认允许华东师大、上海市科委和普陀区政府域名使用 DNS 返回的 RFC 1918 地址或 IPv6 ULA。用 `attachments.private_host_networks` 可为精确主机指定网段，也可用空列表关闭其私网访问。每次重定向独立校验域名和地址，HTTPS 继续校验证书。回环、未指定、链路本地和组播地址仍会拦截。普通采集默认直连并逐跳校验来源白名单，同时兼容本机 TUN 代理的 Fake-IP 网段（`198.18.0.0/15`）；若需通过显式 HTTP 代理访问外部来源（如 OpenAlex、Lens），可设置环境变量 `KB_HTTP_PROXY`（如 `http://127.0.0.1:7890`）或 `KB_USE_ENV_PROXY=1`，来源域名与重定向限制仍照常生效。

删除记录时可勾选「删除时允许后续重采」。在知识库的「重采拦截」中可解除已有拦截，下次采集时可重新入库。

中文搜索目前按包含关系匹配。数据量增大后可基于实际查询耗时评估 FTS5 trigram 索引，迁移时需保留一到两个汉字的检索行为。

政策提取支持条款编号、嵌套申报条件及横排、竖排表格。申报开始时间不写入截止日；旧办法的有效期不覆盖当前政策。明确的“全年常态化申报”记为长期，有具体批次截止日时优先使用日期；“本通知有效期为……至……”按实施期限解析，起效和到期日期均限制在当前政策及其连续期限句，企业资质和证书期限不覆盖政策期限。联合落款在落款区域识别机构，不从引用段落推测发布部门。图解和政策解读等导航链接不参与正文去重，资助力度保留明确的配套比例。

仅提供附件正文的政策在本轮原件归档后，会继续解析与政策名称对应的 PDF、DOCX 或可读取的旧版 DOC，补充支持对象、资助力度、发布部门和有效期。支持 PDF 跨行、跨页的中文和金额。附件封面有明确落款，或文号与公开标记共同确认发文日期时，使用早于转载日期的原文日期。申报表、模板、名单等配套材料和年份明显不符的旧附件不作为正文；有多个候选正文时保留待核对状态。缓存重解析默认离线，人工锁定字段保留。无法读取的加密、损坏或不支持的文件标为“待补全文”。

图片正文和扫描型 PDF 支持本地中文 OCR。正文仅有图片时归档公开图片。明确标注的二维码、装饰横幅、头像及活动照片在下载前过滤。PDF 优先读取文字层，少于 80 个非空白字符且无文字或包含图像的非空页面再渲染识别，混合 PDF 按页处理。长图分片保留必要重叠，跳过纯色分片。大 JPEG 先使用解码缩放，再检查像素上限。OCR 使用至多四个推理线程。

部分页面无法完整通过检查时保留“待补全文”，已识别的文字和标出的低置信行存入关联原件中的“OCR识别结果.html”，仅供人工核对。完整通过检查时可补充抽取字段并标为“OCR待核对”。金额、日期和资格条件须对照原件确认。同一已归档文件按内容哈希和页码复用识别结果，包括确认未识别到正文的结果。模型或读取故障可在后续采集中重试。读取缓存时仍按当前阈值判断。

运行 `start.ps1` 会按 `requirements.txt` 更新依赖；OCR 使用 `rapidocr==3.10.0` 随包提供的中文模型和 ONNX Runtime，PDF 渲染使用 `pypdfium2`，不需要云端 OCR 密钥，识别和缓存重解析不下载模型。旧记录若仅归档了 HTML，须先开启“自动获取原件”进行一次正常采集，将正文图片存入本地，再使用缓存重解析。`config/sources.yaml` 的 `sources.shanghai_policies.ocr` 可关闭 OCR 或调整限制；默认最多 20 张图片、20 个扫描页，每张解码后不超过 2400 万像素，文字检测图像长边最多 1800 像素，文件不超过 50 MiB，平均文字置信度至少 90%、每行至少 80%。原件下载仍受来源域名和访问权限约束；图片链接不可访问、内嵌 data URI、复杂图表，以及文字和重要图片混排的页面仍需人工检查。

如果外部工具清空或删除了政策记录却保留了去重索引，下一次政策入库会在同一事务中清理指向不存在记录的失效索引，然后重新匹配来源。有效索引和人工锁定字段保留；清理在分配新记录编号前执行，避免旧索引误关联到复用的编号。

附件和服务云来源补全遇到同文号或同正文指向多条历史记录时，仅在当前来源的唯一键已有明确记录的情况下更新该条目；不合并历史记录，不改变另一条记录的别名归属和人工字段。附件发现重复时记录告警，没有明确当前来源时仍报告冲突，重采拦截照常生效。网页标题中的下拉菜单不参与政策名称提取；有本文文号的网页会识别正文前部的正式落款日期，避免附录较长时误用转载日期。

企业服务云正文缺少明确落款时，可使用接口中经机构名称校验的发布部门；正文落款优先，行业标签不作为支持对象。部门元数据随 HTML 归档，缓存重放同时覆盖 HTML 与企业服务云 JSON，且不下载外部附件。达到分页上限且尚有后续数据时，任务标为部分完成。支持对象优先采用明确的对象、适用或资格条件，宽泛行业范围只取首段，不包含项目目录；仅提供原文链接的页面标为待补全文。

服务云提供原文地址且可取到标题匹配的正文时，直接提取并归档原文。离线重解析优先使用匹配的原文快照。原文失效、不可解析或标题不一致时，副本标为“服务云转载，原文待核对”，工作簿和交付包保留转载来源与归档类型。已有官方内容的记录在转载回退时只补缺失字段，保留官方来源、证据日期和已提取内容。已确认的申报截止日过期时仍标为结束。标题不匹配的副本使用服务云自身的来源标识，留待核对。图解、政策解读、打印和分享导航的纯文本形式从正文与去重签名中排除，政策条款中的解读职责保留。申报资格发生变化的同名内容按各自版本处理。

排查政府站点访问失败时，应使用项目实际配置的请求头和传输路径复测，不把默认 `python-httpx` 请求与项目采集器的响应混为一谈。普陀栏目有 JavaScript 跳转，使用已配置的浏览器采集路径。访问诊断应区分 403、404、跳转和页面选择器失效；原文失效时保留服务云副本与原文快照，涉及申报条件差异的同名内容继续按版本核对。

长期采集从栏目和企业服务云接口发现新政策，不固定某一届赛事、年度、文章编号或申报年份。已移除四个年度详情入口、湖南大学挑战杯停更示例栏目和只剩旧届通知的交大赛事栏目，改用挑战杯官方赛事通知、东华教务学生通知、上海政府便民提示以及市科委办事通知和沪科指南等常年栏目。宽泛栏目按赛事主题和通知用语筛选，排除获奖名单、赛事报道及宣传素材征集。原文中的年度详情链接继续作为出处和原件归档，不把旧网址中的年份替换成新年份。

### 扶持政策直接采集渠道

默认配置包含 28 个网页栏目、1 个赛事直达页、4 组公开接口和 5 个微信公开合集。网址和筛选规则见 [采集配置](config/sources.yaml) 中的 `shanghai_policies`。

| 渠道 | 当前入口 | 数量 |
| --- | --- | ---: |
| 华东师大 | 科技园政策、信息公告和园区动态，校科技处相关政策和成果转化 | 5 |
| 上海市部门 | 市科委政策和申报 9 个栏目，市人社局人事人才和要闻，市经信委产业发展 | 12 |
| 上海市和普陀区政府 | 市政府便民提示，普陀便民提示、区人社局和区科委栏目 | 4 |
| 赛事及人才平台 | 挑战杯通知、全国颠覆性技术创新大赛公告、企业服务云「创客上海」赛事动态、上海国际人才网「海聚英才」检索 | 4 |
| 高校公开补充 | 东华大学教务处学生通知、上海师大妇委会刊载的女大学生创新创业大赛通知 | 2 |
| 乐业普陀 | 公众号菜单中的普陀区政策列表 | 1 |
| 赛事直达页 | OPC 超级个体创新创业大赛 | 1 |
| 公开接口 | 上海市企业服务云政策、益企政策服务月历、创青春全国赛事公告、「创·在上海」站内公告和专业赛 | 4 组 |
| 微信公开合集 | 上海产业政策服务的上海市、普陀区、政策合集、专精特新、服务业 | 5 |

大赛的赛道与组别、参赛要求、奖励和非现金扶持按原文写入政策摘要。网页内嵌的 WebPlus PDF 进入原件归档，按现有正文提取和 OCR 流程处理。

企业服务云的政策继续使用公开接口，常规不限条数采集同时读取[企业服务月历新版](https://shqyfw.h5yunban.cn/qyfwyl-v2/web/index.php#/pages/policy/policy)的政策申报和益企活动，覆盖本月政策、政策预告、当年全年申报及本月报名或举办的活动（含预告）。仍按年份和地区筛选。预测日期只写入摘要，分批受理项目待确认具体批次。活动只按报名日期计算申报状态。缺少可核实原文时保留月历卡片供核对。旧版入口仍需微信授权。常规采集会读取「创·在上海」赛事官网的公开站内公告和专业赛，使用浏览器读取详情并归档可下载的公开文件。专业赛按届保留，报名时间采用页面显示的报名安排。

企业服务云引用的政府原文返回 404 时，若有转载正文，工作台保留服务云入口。增量采集在一天内暂缓重试失效链接。缓存重解析以最近一次成功或 404 记录为准。原站历史快照须与转载的标题、发布日期和正文匹配才能随包交付。正文有差异时，只有事先核对并记录了两份内容 SHA-256 的版本才能用于修正申报日期。

独立 Excel 和 ZIP 都会核验指定原件和镜像附件的 SHA-256。ZIP 还会逐个核验其余政策归档文件。合并文件校验通过后，清单会省略已由它覆盖的失效分件链接。缺少文件或内容有变时，保留未取得提示和原始入口供核查。

首次在新环境中采集需要浏览器渲染的渠道时，安装 Playwright 和 Chromium。这适用于「创·在上海」详情、全国颠覆性技术创新大赛列表、普陀区科委入口及公众号文章。

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
.\.venv\Scripts\python.exe -m playwright install chromium
```

扶持政策全量采集可在「更多 → 全量采集」填写本次各栏目页数上限（1–100），命令行可用 `--policy-page-limit 20`。留空沿用各来源默认页数。该参数影响本次政策列表、创·在上海公告、企业服务云各分类和上海产业政策服务各合集，条数限制仍单独生效。企业服务云返回重复页时停止该分类并记录警告。

政策列表、详情及导出中的「政策核对提示」标记同名记录和早于发布日期的截止日。编号对应工作台记录 ID。同名记录可能属于不同批次，系统保留历史记录供核对。新增的高校与政府来源交叉匹配要求两边的官方附件链接集合相同且至少有两个，核对发布单位、日期、申报条件、金额和摘要后，仅接受唯一的未锁定待审核匹配。

打开「采集与调度 → 采集计划」，在扶持政策一行点击「导入微信链接」。把微信「复制链接」得到的公开文章地址粘贴进去，每行一条，最多 50 条。工作台会合并重复链接，将符合政策筛选规则的文章送入提取和归档流程。运行记录会显示无法读取、重复或未识别为政策的链接，批内其他链接继续处理。

乐业普陀的公开同步内容仍可从普陀区便民提示和区人社局栏目采集。需要由自动采集任务处理的已知乐业普陀文章，可以填入 `config/sources.yaml` 的 `sources.shanghai_policies.leye_putuo_articles`。该配置入口会核对「乐业普陀」账号名称。

「上海产业政策服务」随扶持政策任务自动采集，合集配置在 `sources.shanghai_policies.industry_wechat_albums`。默认按微信发布时间从 2026 年起筛选标题以「申报｜」「政策｜」等分类标识开头的推文，核对账号、标题、发布单位和适用地区，只收上海市级和普陀区政策。首次增量会回溯各合集，后续增量复用完整归档，重试待补全文、附件缺失或本地原件损坏的记录。全量采集可重新读取。手动导入和合集重复命中同一篇文章时，缓存重解析优先使用最近的可用快照。微信要求验证或文章未进入公开合集时，自动采集可能漏收，可用「导入微信链接」补充能公开访问的原文。

与创业、创新有关的讲座、公开课、培训、研修班和工作坊归为「创业创新活动」，可从现有官方栏目采集，也可批量导入公开微信文章。活动摘要会保留原文中的课程时间、地点、主讲人和报名信息。申报状态依明确的报名日期计算。

文章选择器覆盖不限年代的 HTML、WebPlus HTM/PSP 与无年份文章地址；支持栏目单独指定选择器、`rel=next` 和无文字分页按钮。缓存重解析支持无扩展名栏目及带编号的目录分页。政策栏目有明确通知日期且超过 `stale_after_days`（默认 730 天）未更新时，记录停更告警并将本轮标为部分完成；HTTP 403、请求失败和链接选择器失效仍记录失败。网站可能改版或限制访问，常年栏目不等于永久可用，需要查看采集日志。修改配置后重启工作台生效，现有记录、原件、人工字段及重采拦截保留。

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
