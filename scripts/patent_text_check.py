"""Read-only comparison with local incoPat exports. Run python -m scripts.patent_text_check."""
import argparse
import csv
import re
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook

from app.export import csv_value
from app.patent_text import patent_text, suspect_fields
from scripts.patent_health import read_records
from scripts.patent_incopat import clean, application_key


def key(pub, application):
    return clean(pub), application_key(clean(pub), clean(application))


def references(folder):
    for subdir in ("exports", "差集补采"):
        for path in sorted((folder / subdir).rglob("*.xlsx")):
            if path.name.startswith("~$"):
                continue
            book = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = book.active
                sheet.reset_dimensions()
                rows = iter(sheet.values)
                header = [re.sub(r"\s", "", clean(h)) for h in next(rows, ())]
                if not {"公开(公告)号", "申请号"} <= set(header):
                    continue
                for n, row in enumerate(rows, 2):
                    data = dict(zip(header, row))
                    yield key(data.get("公开(公告)号"), data.get("申请号")), data, f"{path.name}#{n}"
            finally:
                book.close()


def compare(records, refs):
    index = {}
    for code, values in records:
        pair = key(values.get("公开/公告号"), values.get("申请号"))
        if not all(pair) or pair in index:
            raise ValueError(f"{code} 缺号或双号不唯一")
        index[pair] = code, values
        for field in sorted(suspect_fields(values)):
            yield code, *pair, field, "库内文本疑点", values[field], "", ""
    seen = set()
    for pair, ref, source in refs:
        if pair not in index:
            continue
        seen.add(pair)
        code, values = index[pair]
        fields = {"发明人": "发明人"}
        if pair[0].startswith("CN"):
            fields.update(专利名称="标题(中文)", 技术摘要="摘要(中文)")
        for field, column in fields.items():
            external = ref.get(column)
            if not external:
                continue
            local = values.get(field)
            if field == "发明人":
                local, external = clean(local).casefold(), clean(external).casefold()
            pattern = r"[\s;、]+" if field == "发明人" else r"\s+"
            if re.sub(pattern, "", clean(patent_text(local))) != re.sub(pattern, "", clean(patent_text(external))):
                yield code, *pair, field, "文本差异", local, external, source
    for pair in sorted(index.keys() - seen):
        yield index[pair][0], *pair, "", "无双号匹配", "", "", ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/workbench.sqlite3"))
    parser.add_argument("--folder", type=Path, default=Path("data/patent-health/incoPat"))
    args = parser.parse_args()
    records = read_records(args.db)
    rows = list(compare(records, references(args.folder)))
    with (args.folder / "专利文本待复核.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow("编号 公告号 申请号 字段 原因 库中值 导出值 来源".split())
        for row in rows:
            writer.writerow([csv_value(value) for value in row])
    print("在库", len(records), "差异或待核", len(rows), Counter(row[3:5] for row in rows))


if __name__ == "__main__":
    main()
