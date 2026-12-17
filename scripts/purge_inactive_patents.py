"""Preview on a copy by default. Use --apply for a backed-up, transactional purge."""
import argparse
from pathlib import Path

from sqlalchemy import select

from app.db import Database, records, request_refresh
from app.store import delete_row


def purge(db, expected=None):
    table = records["patents"]
    with db.write() as conn:
        rows = conn.execute(select(table).where(
            table.c["values"]["法律状态"].as_string() == "无效",
            table.c.is_manual_locked.is_(False))).mappings()
        targets = [row for row in rows if not row["locked_fields"]]
        plan = {(row["id"], row["unique_key"], row["updated_at"]) for row in targets}
        if expected is not None and expected != plan:
            raise RuntimeError("待清理记录有变化，请重新预览")
        for row in targets:
            delete_row(conn, "patents", row)
        if targets:
            request_refresh(conn, retry=True)
        if conn.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise RuntimeError("外键检查失败，回滚清理")
        return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = Database(args.db)
    with db.preview_copy(require_existing=True) as copy:
        plan = purge(copy)
        purge(copy, expected=set())
        print("副本清理", len(plan), "重复执行 0")
    if args.apply and plan:
        print("备份", db.backup_existing("before-inactive-patents"))
        print("正式清理", len(purge(db, expected=plan)))


if __name__ == "__main__":
    main()
