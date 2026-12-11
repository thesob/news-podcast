"""One-off migration: point existing feed enclosures at the GCS audio bucket.

Run AFTER every MP3 has been copied to the bucket (gcloud storage rsync) and
BEFORE the MP3s are removed from docs/:

    python scripts/migrate_audio_urls.py --bucket BUCKET            # dry run
    python scripts/migrate_audio_urls.py --bucket BUCKET --write    # rewrite feeds
    python scripts/migrate_audio_urls.py --bucket BUCKET --verify   # check every URL

Only the <enclosure url="..."> attribute changes. The <guid> keeps its original
Pages URL so podcast apps treat each item as the same episode (no duplicates,
listened/played state kept). build_episode.py carries enclosures forward on
every rebuild, so this rewrite only has to happen once.
"""
import argparse
import re
import sys
import urllib.request
from pathlib import Path

PAGES_BASE = "https://thesob.github.io/news-podcast"
FEEDS = [Path("docs/feed.xml"), Path("docs/es/feed.xml")]
ENCLOSURE_RE = re.compile(r'(<enclosure url=")([^"]+)(" length=")(\d+)(")')


def rewrite(feed: Path, audio_base: str, write: bool) -> int:
    text = feed.read_text(encoding="utf-8")
    changed = 0

    def repl(m):
        nonlocal changed
        url = m.group(2)
        if not url.startswith(PAGES_BASE + "/"):
            return m.group(0)  # already migrated
        changed += 1
        return m.group(1) + audio_base + url[len(PAGES_BASE):] + m.group(3) + m.group(4) + m.group(5)

    new = ENCLOSURE_RE.sub(repl, text)
    print(f"{feed}: {changed} enclosure(s) {'rewritten' if write else 'would change'}")
    if write and changed:
        feed.write_text(new, encoding="utf-8")
    return changed


def verify(feed: Path) -> int:
    bad = 0
    for m in ENCLOSURE_RE.finditer(feed.read_text(encoding="utf-8")):
        url, length = m.group(2), int(m.group(4))
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=30) as r:
                size = int(r.headers.get("Content-Length", -1))
                ctype = r.headers.get("Content-Type", "")
            ok = size == length and ctype.startswith("audio/mpeg")
            problem = f"size {size} != {length} or type {ctype!r}"
        except Exception as e:  # noqa: BLE001 - report, keep checking the rest
            ok, problem = False, str(e)
        if not ok:
            bad += 1
            print(f"  BAD {url}: {problem}")
    print(f"{feed}: {'all OK' if not bad else f'{bad} problem(s)'}")
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    audio_base = f"https://storage.googleapis.com/{args.bucket}"

    if args.verify:
        sys.exit(1 if sum(verify(f) for f in FEEDS) else 0)
    for f in FEEDS:
        rewrite(f, audio_base, args.write)


if __name__ == "__main__":
    main()
