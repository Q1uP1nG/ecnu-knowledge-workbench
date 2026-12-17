import argparse
import json
import sys
from pathlib import Path

from app.collectors import COLLECTORS
from app.db import Database, detached_sqlite
from app.demo import seed
from app.enrich import enrich_records
from app.faculty_identity import confirm_identity, detach_profile, identity_candidates
from app.faculty_keyword_import import apply_faculty_keyword_results
from app.faculty_merge import merge_faculty
from app.importer import import_xlsx, require_excel_import_write_enabled
from app.maintenance import cleanup
from app.paper_faculty import link_faculty_papers
from app.paper_recovery import recover_paper_notation
from app.patent_backfill import backfill_patents
from app.patent_faculty import link_faculty_patents
from app.research_refresh import RESEARCH_SOURCES, refresh_links
from app.runner import OPTIONS, STATUS_KEYS, RunManager, options_for
from app.schema import SPECS
from app.school_data_backfill import backfill_school_data
from app.store import Conflict, list_tombstones, restore_tombstone


SCHOOL_SOURCES = ("ecnu_faculty", "ecnu_openalex_papers", "ecnu_kjc_transfer")


def faculty_group(value):
    try:
        return tuple(int(item) for item in value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("请用逗号分隔师资 ID，例如 123,456") from None


def parser():
    app = argparse.ArgumentParser(description="华东师大科技园知识库采集工作台")
    app.add_argument("--db", help="SQLite 文件路径")
    commands = app.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="写入可重复导入的本地示例")
    enrich = commands.add_parser("enrich", help="从本地科研成果补全师资画像，或用模型整理论文核心问题")
    enrich.add_argument("--kind", choices=("faculty", "papers"), default="faculty")
    enrich.add_argument("--mode", choices=("offline", "llm"), default="offline")
    enrich.add_argument("--dry-run", action="store_true", help="预览字段改动")
    enrich.add_argument("--bare-only", action="store_true", help="仅处理核心字段全空的教师")
    enrich.add_argument("--id", type=int, action="append", dest="ids", help="指定记录 ID，可重复使用")
    enrich.add_argument("--limit", type=int, help="限制单次批量处理数量")
    link_papers = commands.add_parser("link-faculty-papers", help="离线刷新论文与师资关联及已核实的作者姓名")
    link_papers.add_argument("--dry-run", action="store_true", help="预检关联数量、院系回填和作者姓名改动")
    link_patents = commands.add_parser("link-faculty-patents", help="离线刷新专利与师资关联并补空白院系")
    link_patents.add_argument("--dry-run", action="store_true", help="预检关联和院系回填")
    link_patents.add_argument("--patent-code", action="append", help="仅刷新指定专利，可重复指定")
    tombstones = commands.add_parser("tombstones", help="管理删除记录的重采拦截标记")
    tombstone_commands = tombstones.add_subparsers(dest="action", required=True)
    tombstone_commands.add_parser("list").add_argument("--kind", choices=tuple(SPECS))
    restore = tombstone_commands.add_parser("restore")
    restore.add_argument("--kind", choices=tuple(SPECS), required=True)
    restore.add_argument("--key", required=True)
    merge = commands.add_parser("faculty-merge", help="合并已确认同人的师资档案")
    merge.add_argument("--group", type=faculty_group, action="append", required=True, metavar="ID,ID")
    merge.add_argument("--prefer-first", action="store_true", help="保留首条档案，允许合并来自其配置共享目录的同人档案")
    merge.add_argument("--dry-run", action="store_true", help="预览主记录与附件迁移")
    identity = commands.add_parser("faculty-identity", help="核对多院系师资身份并保留各任职档案")
    identity_commands = identity.add_subparsers(dest="action", required=True)
    identity_commands.add_parser("candidates", help="列出同名、同邮箱的跨院系候选")
    identity_commands.add_parser("confirm", help="为已人工确认同人的师资档案建立共同身份").add_argument(
        "--group", type=faculty_group, required=True, metavar="ID,ID")
    identity_commands.add_parser("detach", help="撤销单条师资档案的共同身份").add_argument("id", type=int)
    maintain = commands.add_parser("cleanup", help="裁剪旧快照并清理无引用的附件")
    maintain.add_argument("--keep-snapshots", type=int, default=1, metavar="N")
    maintain.add_argument("--dry-run", action="store_true", help="仅统计待裁剪快照和孤儿文件")
    maintain.add_argument("--vacuum", action="store_true", help="清理后压缩 SQLite 文件")
    backfill = commands.add_parser("backfill-patents", help="用本地快照补齐已有专利的编号与公开文献")
    backfill.add_argument("--dry-run", action="store_true", help="使用临时副本预览回填数量和异常")
    school_data = commands.add_parser("backfill-school-data", help="备份后定向清洗学校侧存量数据")
    school_data.add_argument("--dry-run", action="store_true", help="只在临时一致副本预览")
    faculty_keywords = commands.add_parser("backfill-faculty-keywords", help="回写已核验的 DeepSeek 师资关键词")
    faculty_keywords.add_argument("--dry-run", action="store_true", help="使用临时一致副本预览改动")
    faculty_keywords.add_argument("--model-results", required=True, metavar="DIRECTORY", help="已生成并核验的 DeepSeek 关键词批次")
    notation = commands.add_parser("recover-paper-notation", help="从备份与原始快照定向恢复论文科学记法")
    notation.add_argument("--backup", required=True, type=Path, help="清洗前 SQLite 备份，仅用于读取证据")
    refresh = commands.add_parser("refresh-research", help="预览或重算论文、专利与师资关联")
    for command in (notation, refresh):
        mode = command.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true")
        mode.add_argument("--apply", action="store_true")
    run = commands.add_parser("run", help="执行一次采集")
    run.add_argument("--source", choices=tuple(COLLECTORS), required=True)
    run.add_argument("--mode", choices=("incremental", "full"), default="incremental")
    run.add_argument("--dry-run", action="store_true", help="联网试解析，使用临时数据库模拟启动时的表结构，不写业务记录")
    run.add_argument("--policy-page-limit", type=int, help="扶持政策每个栏目本次最多扫描页数（1–100）")
    run.add_argument("--unlimited", action="store_true", help="移除采集抽样限制")
    run.add_argument("--unit-id", type=int, action="append", dest="unit_ids")
    for field in ("max_units", "max_teachers_per_unit", "max_papers", "publication_year", "max_news_pages", "max_news_items",
                  "max_notices", "max_policies", "max_patents", "skip_recent_days"):
        run.add_argument("--" + field.replace("_", "-"), type=int)
    run.add_argument("--from-updated-date")
    run.add_argument("--from-date", help="专利公开日期起点（YYYY-MM-DD）")
    run.add_argument("--sync-strategy", choices=("publication", "updated"))
    run.add_argument("--sort-order", choices=("asc", "desc"))
    run.add_argument("--replay-cache", action="store_true", default=None, help="使用已有原始快照重解析")
    run.add_argument("--download-cached-attachments", action="store_true", default=None,
                     help="扶持政策重解析时联网补下载尚未归档的公开文件附件")
    run.add_argument("--supplement-only", action="store_true", default=None, help="师资仅补采已验证的院系独立官网")
    run.add_argument("--download-attachments", action=argparse.BooleanOptionalAction, default=None)
    batch = commands.add_parser("run-all", help="依次执行多个采集源的增量任务")
    batch.add_argument("--scope", choices=("school", "research", "all"), default="school")
    for field in ("skip_recent_days", "max_units", "max_teachers_per_unit", "max_papers", "publication_year"):
        batch.add_argument("--" + field.replace("_", "-"), type=int)
    batch.add_argument("--download-attachments", action=argparse.BooleanOptionalAction, default=None)
    load = commands.add_parser("import", help="预检或导入 Excel 工作簿")
    load.add_argument("--file", required=True, metavar="PATH.xlsx")
    load.add_argument("--dry-run", action="store_true", help="只预检，回滚所有数据库改动")
    load.add_argument("--review-status", choices=("pending", "approved"), default="pending")
    load.add_argument("--overwrite-review", action="store_true", help="同时更改已有记录的审核状态")
    return app


def run_all(manager, scope, overrides):
    selected = SCHOOL_SOURCES if scope == "school" else tuple(dict.fromkeys((*SCHOOL_SOURCES, *COLLECTORS)))
    optional = {"ecnu_ops_patents", "ecnu_lens_scholar", "ecnu_lens_patents", "ecnu_library_patents"}
    if scope == "research":
        selected = ("ecnu_openalex_papers", "ecnu_crossref", "ecnu_kjc_transfer",
                    "ecnu_library_patents", "ecnu_ops_patents", "ecnu_patent_pool")
    jobs = [(source, options_for(source, {key: value for key, value in overrides.items() if key in OPTIONS[source]}))
            for source in selected]
    results = []
    for source, options in jobs:
        try:
            if source in optional and not manager.db.source(source)["enabled"]:
                results.append(dict.fromkeys(STATUS_KEYS, 0) | {"source_id": source, "status": "skipped",
                               "reason": "可选源未启用，仍可单独运行或回放"})
                continue
            result = manager.execute(source, "incremental", overrides=options)
        except Conflict as exc:
            result = {"status": "conflict", "error": str(exc), "failed": 1}
        except Exception as exc:
            result = {"status": "failed", "error": str(exc) or type(exc).__name__, "failed": 1}
        results.append(dict.fromkeys(STATUS_KEYS, 0) | result | {"source_id": source})
        if result["status"] == "cancelled":
            break
    totals = {key: sum(item[key] for item in results) for key in STATUS_KEYS}
    statuses = {item["status"] for item in results}
    required_failed = any(item["source_id"] not in optional and
                          (item["failed"] or item["status"] in {"failed", "conflict"}) for item in results)
    status = ("cancelled" if "cancelled" in statuses else
              "failed" if required_failed else
              "partial" if totals["failed"] or statuses & {"partial", "failed", "conflict"} else "succeeded")
    if status == "cancelled":
        related = {key: {"status": "skipped", "reason": "批次已中止"}
                   for key in ("paper_faculty", "patent_faculty")}
    else:
        related = refresh_links(manager.db)
        refresh_state = related.pop("status")
        if refresh_state == "idle":
            related = {key: {"status": "idle", "reason": "无待更新的科研关联"}
                       for key in ("paper_faculty", "patent_faculty")}
        if refresh_state in {"failed", "cancelled"}:
            status = refresh_state
        if refresh_state in {"running", "pending"}:
            related = {key: {"status": "pending", "reason": "另一任务正在刷新"}
                       for key in ("paper_faculty", "patent_faculty")}
            if status == "succeeded":
                status = "partial"
    return {"scope": scope, "status": status, **totals, "sources": results, **related}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    argument_parser = parser()
    args = argument_parser.parse_args()
    if args.command in {"recover-paper-notation", "refresh-research"} and not args.db:
        argument_parser.error("请使用 --db 显式指定现有 SQLite 文件")
    if args.command in {"backfill-patents", "backfill-faculty-keywords", "backfill-school-data"} and not (args.dry_run or args.db):
        argument_parser.error("正式回填须使用 --db 显式指定现有 SQLite 文件")
    if args.command == "import" and not args.dry_run:
        require_excel_import_write_enabled()

    def execute(db):
        if args.command in {"enrich", "backfill-school-data", "backfill-faculty-keywords", "recover-paper-notation"}:
            if not db.path.is_file():
                raise ValueError("数据库文件不存在")
            if args.command == "enrich" or (args.apply if args.command == "recover-paper-notation" else not args.dry_run):
                db.initialize()
        if args.command == "recover-paper-notation":
            return recover_paper_notation(db, args.backup, apply=args.apply)
        if args.command == "refresh-research":
            if not db.path.is_file():
                raise ValueError("数据库文件不存在")
            if args.apply:
                db.initialize()
                return {"dry_run": False, **refresh_links(db, force=True)}
            with detached_sqlite(db.path) as target:
                preview = Database(target, db.config_path)
                try:
                    preview.initialize()
                    return {"dry_run": True, **refresh_links(preview, force=True)}
                finally:
                    preview.engine.dispose()
        if args.command == "backfill-patents":
            return backfill_patents(db, dry_run=args.dry_run)
        if args.command == "backfill-faculty-keywords":
            return apply_faculty_keyword_results(db, args.model_results, dry_run=args.dry_run)
        if args.command == "backfill-school-data":
            return backfill_school_data(db, dry_run=args.dry_run)
        if args.command == "faculty-identity":
            if args.action == "candidates":
                with db.preview_copy(require_existing=True) as preview:
                    preview.initialize()
                    return {"candidates": identity_candidates(preview)}
            db.initialize()
            return detach_profile(db, args.id) if args.action == "detach" else confirm_identity(db, args.group)
        if args.command == "enrich":
            return enrich_records(db, kind=args.kind, mode=args.mode, dry_run=args.dry_run,
                                  bare_only=args.bare_only, ids=args.ids, limit=args.limit)
        if args.command in {"link-faculty-papers", "link-faculty-patents"}:
            command = link_faculty_papers if args.command == "link-faculty-papers" else link_faculty_patents
            options = {"patent_codes": args.patent_code} if command is link_faculty_patents else {}
            if args.dry_run:
                with db.research_preview() as preview:
                    return command(preview, dry_run=True, **options)
            db.initialize()
            return command(db, **options)
        if args.command == "faculty-merge":
            if args.dry_run:
                with db.research_preview() as preview:
                    return merge_faculty(preview, args.group, dry_run=True, prefer_first=args.prefer_first)
            db.initialize()
            return merge_faculty(db, args.group, dry_run=args.dry_run, prefer_first=args.prefer_first)
        if args.command == "cleanup":
            if not args.dry_run and db.path.is_file():
                db.initialize()
            return cleanup(db, keep_snapshots=args.keep_snapshots, dry_run=args.dry_run, vacuum=args.vacuum)
        db.initialize()
        if args.command == "seed":
            return seed(db)
        if args.command == "tombstones":
            if args.action == "list":
                return {"tombstones": list_tombstones(db, args.kind)}
            return {"restored": restore_tombstone(db, args.kind, args.key)}
        if args.command == "run-all":
            overrides = {name: value for name, value in vars(args).items()
                         if name not in {"db", "command", "scope"} and value is not None}
            return run_all(RunManager(db), args.scope, overrides)
        if args.command == "import":
            if not args.file.lower().endswith(".xlsx"):
                raise ValueError("请选择 .xlsx 工作簿")
            with open(args.file, "rb") as stream:
                return import_xlsx(db, stream, dry_run=args.dry_run, review_status=args.review_status,
                                   overwrite_review=args.overwrite_review)
        options = {k: v for k, v in vars(args).items()
                   if v is not None and k not in {"db", "command", "source", "mode", "dry_run", "unlimited"}}
        result = RunManager(db).execute(args.source, args.mode, overrides=options,
                                        unlimited=args.unlimited, dry_run=args.dry_run)
        if not args.dry_run and args.source in RESEARCH_SOURCES and result["status"] != "cancelled":
            result["collection_status"] = result["status"]
            refresh = result["research_refresh"] = refresh_links(db)
            if refresh["status"] in {"failed", "cancelled"}:
                result["status"] = refresh["status"]
            elif refresh["status"] in {"cancelled", "running", "pending"} and result["status"] == "succeeded":
                result["status"] = "cancelled" if refresh["status"] == "cancelled" else "partial"
        return result
    db = Database(args.db)
    try:
        if args.command in {"import", "run", "enrich"} and args.dry_run:
            with db.preview_copy(require_existing=args.command == "enrich" or (args.command == "run" and bool(args.replay_cache))) as preview:
                preview.input_root = db.path.parent
                result = execute(preview)
        else:
            result = execute(db)
    finally:
        db.engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    status = result.get("status")
    if args.command == "run-all" and status == "partial":
        return 0  # Required failures are already classified as failed by run_all.
    return 130 if status == "cancelled" else 1 if result.get("failed") or status == "failed" else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, LookupError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from None
