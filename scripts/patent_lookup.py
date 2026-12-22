"""Read-only lookup experiment. Cache only public bibliographic fields."""
import argparse
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from app.patent_identity import complete_cn_application_number
from app.patent_text import patent_text


def bibliography_text(tag):
    for node in tag.select("sub,sup"):
        node.replace_with(patent_text(f"<{node.name}>{node.get_text(strip=True)}</{node.name}>"))
    tag.smooth()
    return tag.get_text(" ", strip=True)


def parse_publication(html, number):
    page = BeautifulSoup(html, "lxml")

    def fields(key):
        return list(dict.fromkeys(t.get_text(" ", strip=True) for t in page.select(f'dd[itemprop="{key}"]')))

    def first(key):
        tag = page.select_one(f'[itemprop="{key}"]')
        if tag and key == "title":
            return bibliography_text(tag)
        return tag.get_text(" ", strip=True) if tag else ""

    if first("publicationNumber") != number:
        return {"error": "document mismatch"}
    grants = sorted(set(re.findall(r"\bCN\d{7,9}[BCSUY]\b", " ".join(fields("directAssociations")))))
    return {"publication": number, "title": first("title"), "application": first("applicationNumber"),
            "grants": grants,
            "current": fields("assigneeCurrent"), "original": fields("assigneeOriginal"),
            "status": first("status"), "date": first("publicationDate"), "inventors": fields("inventor")}


def fetch(client, number):
    languages = ("zh", "en") if number.startswith("CN") else ("en",)
    for lang in languages:
        url = f"https://patents.google.com/patent/{number}/{lang}"
        time.sleep(1)
        try:
            response = client.get(url)
        except httpx.HTTPError as exc:
            return {"error": type(exc).__name__, "url": url}
        if response.status_code == 404:
            continue
        if response.status_code != 200:
            return {"error": str(response.status_code), "url": url}
        return dict(parse_publication(response.content, number), url=url)
    return {"error": "404", "url": url}


def application_id(raw):
    m = re.fullmatch(r"CN[ABU]?(\d{12})(?:\.?([0-9X]))?[AFU]?", re.sub(r"\s+", "", raw.upper()))
    if not m:
        return ""
    canonical = complete_cn_application_number(m[1])
    return canonical if canonical and (not m[2] or canonical.endswith("." + m[2])) else ""


def resolve(queue, results):
    """Search snippets are hints. Only page metadata can match an application."""
    folder = queue.parent / "publications"
    folder.mkdir(exist_ok=True)
    wanted = {r["number"] for r in map(json.loads, queue.read_text(encoding="utf8").splitlines())
              if r["kind"] == "application"}
    candidates = {n for n in results if re.fullmatch(r"CN\d{7,9}[ABCSUY]\d?", n)}
    with httpx.Client(timeout=12, follow_redirects=False) as client, ThreadPoolExecutor(3) as pool:
        for phase in range(2):
            def needed(n):
                path = folder / (n + ".json")
                return not path.exists() or json.loads(path.read_text(encoding="utf8")).get("error") in {
                    "ConnectError", "ReadTimeout", "ConnectTimeout", "502", "503", "504"}
            pending = sorted(n for n in candidates if needed(n))
            print("phase", phase, "pages", len(pending), flush=True)
            for start in range(0, len(pending), 3):
                group = pending[start:start + 3]
                for number, data in zip(group, pool.map(lambda n: fetch(client, n), group)):
                    (folder / (number + ".json")).write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
                    if data.get("error") in {"403", "429"}:
                        print("stopped", data["error"], flush=True)
                        return
                if start % 60 == 0:
                    print("processed", start + len(group), flush=True)
            candidates = set()
            for path in folder.glob("*.json"):
                data = json.loads(path.read_text(encoding="utf8"))
                if application_id(data.get("application", "")) in wanted:
                    candidates.update(data.get("grants", []))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("queue", type=Path)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--references", type=Path, help="Text file of publication IDs from public search results")
    args = parser.parse_args()
    if args.references:
        resolve(args.queue, args.references.read_text(encoding="utf8").splitlines())
        return
    tasks = [json.loads(line) for line in args.queue.read_text(encoding="utf8").splitlines()]
    out = args.queue.parent / "publications"
    out.mkdir(exist_ok=True)
    count = 0
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        for task in tasks:
            number = task["number"]
            if task["kind"] != "publication" or not re.fullmatch(r"[A-Z]{2}\d{6,12}[BCUSY]\d?", number):
                continue
            path = out / (number + ".json")
            if path.exists() and "error" not in json.loads(path.read_text(encoding="utf8")):
                continue
            if args.limit is not None and count >= args.limit:
                break
            data = fetch(client, number)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
            count += 1
            if count % 10 == 0 or data.get("error"):
                print(count, number, data.get("error", "ok"), flush=True)
            if data.get("error") in {"403", "429"}:
                break


if __name__ == "__main__":
    main()
