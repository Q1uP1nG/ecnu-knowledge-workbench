"""Run python -m scripts.patent_incopat to report, add --apply to purge confirmed expirations."""
import argparse
import csv
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

from app.export import csv_value
from scripts.patent_health import read_records

SCHOOL = "华东师范大学"
FIELDS = ("公开(公告)号", "申请号", "申请人", "当前权利人", "专利有效性", "当前法律状态", "法律状态", "失效日")


def clean(value):
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def extract(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = book.active
        # Some incoPat exports declare A1 as the entire used range.
        sheet.reset_dimensions()
        rows = iter(sheet.values)
        header = list(map(clean, next(rows, ())))
        if any(header.count(field) != 1 for field in FIELDS):
            raise ValueError(f"{path} 缺列或列名重复，请检查 {FIELDS}")
        for n, row in enumerate(rows, 2):
            if any(row):
                data = dict(zip(header, row))
                yield f"{path.name}#{n}", tuple(clean(data.get(k)) for k in FIELDS)
    finally:
        book.close()


def application_key(pub, value):
    if pub.startswith("US") and re.fullmatch(r"US(?:\d{8}|\d{2}/\d{3},\d{3})", value):
        return value.replace("/", "").replace(",", "")
    return value


def compare(records, entries):
    index = defaultdict(list)
    for code, values in records:
        pub = clean(values.get("公开/公告号"))
        if pub:
            index[pub].append((code, values))
    sources = defaultdict(list)
    variants = Counter()
    for source, item in entries:
        if item not in sources:
            variants[item[0]] += 1
        sources[item].append(source)
    for item, files in sources.items():
        pub, app, applicant, owner, validity, status, history, expired = item
        matches = index.get(pub, [])
        code, values = matches[0] if len(matches) == 1 else ("", {})
        if pub.startswith("US"):
            owners = {s.strip().casefold() for s in owner.split(";") if s.strip()}
            school_names = {SCHOOL, "east china normal university"}
        else:
            owners = {s.strip() for s in re.split("[;,、]", owner) if s.strip()}
            school_names = {SCHOOL}
        if variants[pub] > 1:
            check = "导出记录冲突"
        elif not code:
            check = "公告号未唯一匹配"
        elif not app or application_key(pub, app) != application_key(pub, clean(values.get("申请号"))):
            check = "申请号待核"
        else:
            check = "双号一致"
        if not owners or owner in ("-", "--", "未知"):
            holding = "待核"
        elif not owners.intersection(school_names):
            holding = "未列华东师大"
        else:
            holding = "单独持有" if len(owners) == 1 else "共同持有"
        yield [code, pub, app, check, values.get("法律状态") or "", validity, status,
               expired, holding, applicant, owner, "有" if "专利权的转移" in history else "",
               "; ".join(files)]


def receipts(folder):
    """Read completed batches only. Keep historical transfers separate from unmatched numbers."""
    result = {}
    for path in sorted((folder / "processed").glob("*.csv")):
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                key = (row["公告号"], row["申请号"])
                if key not in result or (result[key]["导出日期"], result[key]["处理"] == "已失效移除") < (
                        row["导出日期"], row["处理"] == "已失效移除"):
                    result[key] = row
    return result


def confirmed_expiry(item):
    pub, app, _, _, validity, status, history, expired = item
    if validity != "失效" or not app or not re.fullmatch(r"CN\d{9}[BUS]", pub):
        return False
    events = [s.strip() for s in history.split("#") if s.strip()]
    if not events:
        return False
    try:
        end = datetime.fromisoformat(expired).date()
        dates = [datetime.strptime(re.match(r"法律状态公告日:(\d{8});", e)[1], "%Y%m%d").date()
                 for e in events]
    except (TypeError, ValueError):
        return False
    if not end <= dates[-1] == max(dates) <= date.today():
        return False
    reasons = {"未缴年费": ("未缴年费专利权终止",), "期限届满": ("专利权有效期届满", "专利权期限届满"),
               "主动放弃": ("专利权的主动放弃",), "全部无效": ("专利权全部无效",)}
    return any(f"法律状态:{reason};" in events[-1] for reason in reasons.get(status, ()))


def purge_verified(db, entries, expected=None):
    from sqlalchemy import select
    from app.db import records, request_refresh, research_link_overrides
    from app.store import delete_row
    table = records["patents"]
    evidence = dict(entries)
    with db.write() as conn:
        existing = {r["record_code"]: r for r in conn.execute(select(table)).mappings()}
        sources = ((code, r["values"]) for code, r in existing.items())
        applications = Counter(clean(r["values"].get("申请号")) for r in existing.values())
        plan = {}
        for row in compare(sources, entries):
            code, pub, app, check = row[:4]
            if check != "双号一致" or applications[app] != 1:
                continue
            item = evidence[row[-1].split("; ")[0]]
            if not confirmed_expiry(item):
                continue
            rec = existing[code]
            if rec["is_manual_locked"] or rec["locked_fields"] or conn.scalar(
                    select(research_link_overrides.c.record_id).where(
                        research_link_overrides.c.target_kind == "patents",
                        research_link_overrides.c.record_id == rec["id"])):
                continue
            plan[code] = (rec["id"], rec["updated_at"], rec["unique_key"], rec["values"], row)
        if expected is not None and plan != expected:
            raise RuntimeError("副本与正式库的待清理清单不一致")
        for code in plan:
            delete_row(conn, "patents", existing[code], block_recrawl=True)
        if plan:
            request_refresh(conn, retry=True)
            if conn.exec_driver_sql("PRAGMA foreign_key_check").first() or (
                    conn.exec_driver_sql("PRAGMA quick_check").scalar() != "ok"):
                raise RuntimeError("完整性检查失败，已回滚")
    return plan


def apply_expirations(path, folder, entries):
    from app.db import Database
    db = Database(path)
    with db.preview_copy(require_existing=True) as copy:
        plan = purge_verified(copy, entries)
        purge_verified(copy, entries, expected={})
    if not plan:
        print("无新增已核实失效记录")
        return
    print("副本验证通过", sorted(plan), "备份", db.backup_existing("before-incopat-expiry"))
    archive = folder / "processed"
    archive.mkdir(parents=True, exist_ok=True)
    target = archive / datetime.now().strftime("expiry-%Y%m%d-%H%M%S-%f.csv")
    pending = target.with_suffix(".pending")
    prior = receipts(folder)
    with pending.open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow("原编号 公告号 申请号 专利名称 专利有效性 当前法律状态 当前权利人 权属 失效日 处理 导出日期 来源行".split())
        for code, (_, _, _, values, row) in plan.items():
            old = prior.get((row[1], row[2]), {})
            stamp = old.get("导出日期") if old.get("来源行") == row[-1] else date.today().isoformat()
            writer.writerow([csv_value(v) for v in (code, row[1], row[2], values["专利名称"],
                            row[5], row[6], row[10], row[8], row[7][:10], "已失效移除", stamp, row[-1])])
    purge_verified(db, entries, expected=plan)
    pending.rename(target)
    print("已移除", len(plan), target)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/workbench.sqlite3"))
    parser.add_argument("--folder", type=Path, default=Path("data/patent-health/incoPat"))
    parser.add_argument("--apply", action="store_true", help="备份后删除已核实失效专利，默认只生成核验报告")
    args = parser.parse_args()
    files = sorted((args.folder / "exports").glob("*.xlsx"))
    entries = [entry for path in files if not path.name.startswith("~$") for entry in extract(path)]
    if args.apply:
        apply_expirations(args.db, args.folder, entries)
    records = read_records(args.db)
    present = {clean(v.get("公开/公告号")) for _, v in records}
    rows = list(compare(records, entries))
    if not rows:
        parser.error("exports 目录中没有可核验的记录")
    done = receipts(args.folder)
    review = []
    for r in rows:
        old = done.get((r[1], r[2]))
        if (old and old["处理"] == "已失效移除" and r[1] not in present and r[3] == "公告号未唯一匹配"
                and r[5] == "失效" and r[6] == old["当前法律状态"] and r[7][:10] == old["失效日"]
                and r[12] == old["来源行"]):
            r[0], r[3] = old["原编号"], "已失效移除"
        elif (old and old["处理"] == "已转出移除" and r[1] not in present and r[3] == "公告号未唯一匹配"
                and r[8] == "未列华东师大" and r[10] == old["当前权利人"]
                and r[12] == old["来源行"] and r[5:8] == ["有效", "授权", ""]):
            r[0], r[3] = old["原编号"], "已转出移除"
        elif (r[3] != "双号一致" or r[5:8] != ["有效", "授权", ""]
              or r[8] not in ("单独持有", "共同持有")):
            review.append(r)
    for name, subset in (("核验明细", rows), ("待复核", review),
                         ("已失效移除", [r for r in rows if r[3] == "已失效移除"])):
        with (args.folder / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["库中编号", "公告号", "申请号", "匹配", "库中法律状态", "专利有效性",
                             "当前法律状态", "失效日", "权属", "申请人", "当前权利人", "转移记录", "来源行"])
            for row in subset:
                writer.writerow([csv_value(v) for v in row])
    print(len(rows), "待复核", len(review), Counter((r[3], r[5], r[6], r[8]) for r in rows))


if __name__ == "__main__":
    main()
