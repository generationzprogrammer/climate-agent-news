"""Full texts of the daily news for the text database of zerocarbonx.cn (GREEN, 2026-11-30).

The Aliyun server behind zerocarbonx.cn cannot reach Google News (most daily items are Google News wrappers) and many
publishers, so the bodies are fetched here, on GitHub's runners, and published on the branch `daily-texts`; the server
reads them through api.github.com, translates them with its own model and shows original and translation in its text
database. No model is called here.

Candidates: every article of data/climate.db published in the last --days Beijing days. The publisher page is found as
the private daily full-text run finds it (scripts/daily_fulltext_v2.py): an article of the same title from a direct
source, the wrapper's public redirect or anchor, or the publisher's own site and sitemaps (PublisherRecovery) — never a
private Google endpoint. Pages are fetched by the robots- and SSRF-aware Fetcher of fulltext_pilot.py; paywalls, logins,
robots exclusions and HTTP 401/403 are respected and recorded, not retried (429: again after three hours). A body is kept only when extract() finds
a complete article (no completeness flags; at least 500 characters, 250 for Chinese text).

Output (--out, the branch's files, rewritten each run):
  texts/<YYYY-MM-DD>.json   {canonical_url: {"u": page url, "t": title, "p": publisher, "x": body, "at": fetched at}}
  state.json                {canonical_url: {"d": day, "s": fetched|blocked|pending, "e": reason, "n": attempts, "r": retry after}}
Days older than --keep-days leave both.

    python scripts/grenn_daily_texts.py --out out [--days 7] [--keep-days 10] [--max-minutes 40] [--workers 6]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import collections
import json
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from fulltext_pilot import Fetcher, StopFetch, extract, text_key  # noqa: E402
from daily_evidence import PublisherRecovery  # noqa: E402
from daily_fulltext_v2 import clean_url, reason  # noqa: E402

BEIJING = timezone(timedelta(hours=8))
BLOCKED = ("metadata_only", "paywall", "registration_wall", "robots_disallowed", "http_401", "http_403")  # 429: tried again hours later
MAX_ATTEMPTS = 4
RETRY_SECONDS = 3 * 3600


def local_day(value) -> str | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp.astimezone(BEIJING).date().isoformat() if stamp.tzinfo else None


def candidates(db_path: Path, days: int) -> list:
    first = (datetime.now(BEIJING).date() - timedelta(days=days - 1)).isoformat()
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = []
    for r in db.execute("SELECT a.canonical_url, a.title_original, a.published_at_utc, a.metadata_json, s.name AS source_name "
                        "FROM articles a JOIN sources s USING(source_id) ORDER BY a.published_at_utc DESC"):
        day = local_day(r["published_at_utc"])
        if not day or day < first:
            continue
        try:
            url = clean_url(r["canonical_url"])
        except ValueError:
            continue
        meta = json.loads(r["metadata_json"] or "{}")
        rows.append({"url": url, "title": (r["title_original"] or "").strip(), "day": day,
                     "publisher": meta.get("publisher_name") or r["source_name"] or "",
                     "meta": {"publisher_homepage": meta.get("publisher_homepage"), "publisher_name": meta.get("publisher_name"),
                              "publisher_url": meta.get("publisher_url"), "published_at_utc": r["published_at_utc"]}})
    db.close()
    return rows


# extract() flags it may raise on a real article; a long enough body is kept despite them (zerocarbonx.cn,
# 2026-12-02). Script / data noise, replacement characters and unfollowed pagination are never accepted.
SOFT_FLAGS = {"no_explicit_article_container", "last_block_needs_review", "source_block_coverage_below_90pct"}


def complete_enough(body: str, flags: list) -> bool:
    chinese = len(re.findall(r"[一-鿿]", body)) > len(body) * .35
    if len(body) < (250 if chinese else 500):
        return False
    if not flags:
        return True
    return set(flags) <= SOFT_FLAGS and len(body) >= (600 if chinese else 1500)


def fetch_one(job: dict, fetcher: Fetcher, known: dict, deadline: float) -> dict:
    """The article's body, or why there is none."""
    timing = collections.defaultdict(float)
    url = job["url"]
    if urlsplit(url).hostname == "news.google.com":
        url = job["meta"].get("publisher_url")
        if not url or urlsplit(url).hostname == "news.google.com":
            url, _ = fetcher.resolve({"url": job["url"], "title": job["title"], "stratum": "google_wrapper",
                                      "publisher_homepage": job["meta"].get("publisher_homepage")}, known, timing)
        if not url:
            url = PublisherRecovery(fetcher, deadline).resolve(job["title"], job["meta"], timing)
        if not url:
            raise StopFetch("publisher_url_unresolved")
    final, html, _raw, _headers = fetcher.get(clean_url(url), timing)
    body, checks = extract(html, job["title"], final)
    if not complete_enough(body, checks.get("completeness_flags") or []):
        raise StopFetch("fulltext_completeness_review")
    return {"u": final, "t": job["title"], "p": job["publisher"], "x": body.strip(),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--db", type=Path, default=ROOT / "data" / "climate.db")
    cli.add_argument("--days", type=int, default=7)
    cli.add_argument("--keep-days", type=int, default=10)
    cli.add_argument("--max-minutes", type=float, default=40)
    cli.add_argument("--workers", type=int, default=6)
    args = cli.parse_args(argv)

    out = args.out
    (out / "texts").mkdir(parents=True, exist_ok=True)
    state_path = out / "state.json"
    state = json.loads(state_path.read_text("utf-8")) if state_path.exists() else {}
    files = {p.stem: json.loads(p.read_text("utf-8")) for p in (out / "texts").glob("*.json")}

    rows = candidates(args.db, args.days)
    known = {text_key(re.split(r"\s[-–|]\s", r["title"])[0]): r["url"] for r in rows if urlsplit(r["url"]).hostname != "news.google.com"}
    now = time.time()
    todo = [r for r in rows if r["title"] and (s := state.get(r["url"], {})).get("s") not in ("fetched", "blocked")
            and s.get("n", 0) < MAX_ATTEMPTS and s.get("r", 0) <= now]
    deadline = time.monotonic() + args.max_minutes * 60
    fetcher = Fetcher()
    lock = threading.Lock()
    counts = collections.Counter()

    def work(job):
        if time.monotonic() > deadline:
            return
        previous = state.get(job["url"], {})
        try:
            doc = fetch_one(job, fetcher, known, deadline)
            with lock:
                files.setdefault(job["day"], {})[job["url"]] = doc
                state[job["url"]] = {"d": job["day"], "s": "fetched", "n": previous.get("n", 0) + 1}
                counts["fetched"] += 1
        except Exception as exc:  # recorded, never fatal
            why = reason(exc)
            blocked = any(k in why for k in BLOCKED)
            with lock:
                state[job["url"]] = {"d": job["day"], "s": "blocked" if blocked else "pending", "e": why,
                                     "n": previous.get("n", 0) + 1, "r": 0 if blocked else int(time.time() + RETRY_SECONDS)}
                counts["blocked" if blocked else "pending"] += 1
                counts["why:" + why] += 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, todo))

    oldest = (datetime.now(BEIJING).date() - timedelta(days=args.keep_days - 1)).isoformat()
    state = {u: s for u, s in state.items() if s.get("d", "") >= oldest}
    for day in list(files):
        if day < oldest:
            files.pop(day)
            (out / "texts" / f"{day}.json").unlink(missing_ok=True)
    for day, docs in files.items():
        (out / "texts" / f"{day}.json").write_text(json.dumps(docs, ensure_ascii=False, separators=(",", ":")), "utf-8")
    state_path.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), "utf-8")
    summary = {"candidates": len(rows), "tried": len(todo), **{k: v for k, v in counts.items() if not k.startswith("why:")},
               "reasons": dict(collections.Counter({k[4:]: v for k, v in counts.items() if k.startswith("why:")}).most_common(12)),
               "texts": sum(len(d) for d in files.values()), "days": sorted(files)}
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
