"""Preview with python -m scripts.backfill_cn_grants, pass --apply to back up and write."""
import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import select, update

from app.db import Database, digest, now, patent_keys, patent_publications, patent_revoked_keys, records
from app.patent_documents import GRANT_ANNOUNCEMENT
from app.patent_identity import cn_grant_number, patent_key, patent_lookup_keys
from app.patent_storage import save_patent_keys


def backfill(db):
    table = records["patents"]
    counts = Counter()
    owners = defaultdict(set)
    variants = defaultdict(set)

    def register(key, owner):
        if key and re.fullmatch(r"patent:[0-9]{12}(?:\.[0-9X])?", key):
            stem = key.split(".")[0]
            owners[stem].add(owner)
            if "." in key:
                variants[stem].add(key)

    with db.write() as conn:
        granted = set(conn.scalars(select(patent_publications.c.patent_id).where(
            patent_publications.c.jurisdiction == "CN", patent_publications.c.stage == GRANT_ANNOUNCEMENT)))
        revoked = set(conn.scalars(select(patent_revoked_keys.c.key)))
        for key, owner in conn.execute(select(patent_keys.c.key, patent_keys.c.record_id)):
            register(key, owner)
        rows = conn.execute(select(table)).mappings().all()
        for row in rows:
            for key in (row["unique_key"], row["number_key"], patent_key("", row["values"].get("专利号")),
                        patent_key("", row["values"].get("申请号"))):
                register(key, row["id"])
        for row in rows:
            values, rid = row["values"], row["id"]
            number = values.get("专利号")
            if not isinstance(number, str) or not re.fullmatch(r"[0-9]{12}", number):
                counts["非裸号或空值"] += 1
                continue
            if row["is_manual_locked"] or "专利号" in (row["locked_fields"] or ()):
                counts["人工锁定"] += 1
                continue
            if rid not in granted:
                counts["缺少中国授权公告"] += 1
                continue
            formatted = cn_grant_number(values.get("申请号"), values.get("申请日"))
            if not formatted or formatted[2:14] != number:
                counts["申请号不符或校验失败"] += 1
                continue
            key = patent_key("", formatted)
            keys = patent_lookup_keys((key,))
            stem = patent_key("", number)
            if (owners[stem] != {rid} or variants[stem] - {key} or revoked.intersection(keys)
                    or row["number_key"] not in (None, *keys)):
                counts["编号冲突或已撤销"] += 1
                continue
            new_values = values | {"专利号": formatted}
            conn.execute(update(table).where(table.c.id == rid).values(
                values=new_values, number_key=key, content_hash=digest(new_values), updated_at=now()))
            save_patent_keys(conn, rid, keys)
            counts["回填"] += 1
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = Database(args.db)
    if not db.path.is_file():
        parser.error("数据库不存在")
    with db.preview_copy(require_existing=True) as copy:
        plan = backfill(copy)
        if backfill(copy).get("回填", 0):
            raise RuntimeError("副本重复运行仍会改动记录")
        print("副本预览", json.dumps(plan, ensure_ascii=False))
    if args.apply and plan.get("回填"):
        print("备份", db.backup_existing("before-cn-grants"))
        print("正式回填", json.dumps(backfill(db), ensure_ascii=False))


if __name__ == "__main__":
    main()
