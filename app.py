import argparse
import base64
import html
import json
import os
import re
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
import urllib3
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

FALLBACK_DOMAINS = [
    "https://rdza2j.movielinkbd.cx",
    "https://movielinkbd.tv",
    "https://movielinkbd.one",
]
FILTER_PATH = "/filter/movies+hindidub"
DEFAULT_CATEGORY = os.getenv("CATEGORY_LABEL", "Hindi Dubbed")
OUTPUT_FILE = os.getenv(
    "OUTPUT_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "hindidub_movies.json"),
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(msg, flush=True)


def create_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def build_headers(referer: str = "", dest: str = "document", site: str = "same-origin", cookie: str = "") -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": dest,
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": site,
    }
    if referer:
        headers["Referer"] = referer
    if cookie:
        headers["Cookie"] = cookie
    return headers


def fetch_single(
    session: requests.Session,
    url: str,
    referer: str = "",
    dest: str = "document",
    cookie: str = "",
    timeout: int = 20,
) -> dict:
    try:
        resp = session.get(
            url,
            headers=build_headers(referer, dest, "same-origin", cookie),
            timeout=timeout,
            verify=False,
            allow_redirects=True,
        )
        return {
            "body": resp.text or "",
            "code": resp.status_code,
            "error": "",
        }
    except Exception as exc:
        return {
            "body": "",
            "code": 0,
            "error": str(exc),
        }


def fetch_batch(
    session: requests.Session,
    requests_map: dict,
    dest: str = "document",
    max_workers: int = 5,
    cookie: str = "",
) -> dict:
    if not requests_map:
        return {}

    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_key = {
            executor.submit(
                fetch_single,
                session,
                req["url"],
                req.get("referer", ""),
                dest,
                cookie,
                20,
            ): key
            for key, req in requests_map.items()
        }
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                res = future.result()
                results[key] = res["body"]
            except Exception:
                results[key] = ""

    for key, req in requests_map.items():
        if not results.get(key):
            time.sleep(0.4)
            retry = fetch_single(session, req["url"], req.get("referer", ""), dest, cookie, 20)
            results[key] = retry["body"]

    return results


def probe_single_item(session: requests.Session, url: str, referer: str = "") -> dict:
    info = {"url": url, "type": "", "size": 0}
    try:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Accept": "*/*",
            "Range": "0-0",
        }
        with session.get(url, headers=headers, timeout=12, verify=False, allow_redirects=True, stream=True) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if ctype:
                info["type"] = ctype.strip().lower()

            crange = resp.headers.get("Content-Range", "")
            m = re.search(r"/(\d+)", crange)
            if m:
                info["size"] = int(m.group(1))
            else:
                clen = resp.headers.get("Content-Length", "").strip()
                if clen.isdigit() and int(clen) > 1:
                    info["size"] = int(clen)
    except Exception:
        pass
    return info


def probe_batch(session: requests.Session, requests_map: dict, max_workers: int = 6) -> dict:
    if not requests_map:
        return {}

    meta = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_key = {
            executor.submit(probe_single_item, session, req["url"], req.get("referer", "")): key
            for key, req in requests_map.items()
        }
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                meta[key] = future.result()
            except Exception:
                meta[key] = {"url": requests_map[key]["url"], "type": "", "size": 0}
    return meta


def decode_lcg_xor(b64_str: str, hex_seed: str, rounds: int = 300) -> str:
    try:
        x = int(hex_seed, 16) & 0xFFFFFFFF
        for _ in range(rounds):
            x = (x * 1103515245 + 12345) & 0xFFFFFFFF

        raw = base64.b64decode(b64_str)
        out = bytearray()
        for b in raw:
            x = (x * 1103515245 + 12345) & 0xFFFFFFFF
            out.append(b ^ ((x >> 16) & 0xFF))
        return out.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def decode_escapes(text: str) -> str:
    text = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return text.replace("\\/", "/")


def find_iframe_src(page_html: str) -> str:
    if not page_html:
        return ""

    patterns = [
        r'<iframe[^>]+id=["\']mlbdHdFrame["\'][^>]+src=["\']([^"\']+)["\']',
        r'<iframe[^>]+src=["\']([^"\']+)["\'][^>]+id=["\']mlbdHdFrame["\']',
        r'<iframe[^>]+src=["\'](\/p\/[^"\']+)["\']',
    ]
    for pat in patterns:
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
            return html.unescape(m.group(1).strip())
    return ""


def parse_iframe_candidates(iframe_html: str) -> dict:
    raw_urls = []
    normalized = decode_escapes(iframe_html)

    for u in re.findall(r'https?://[^\s"\'<>\\]+/[^\s"\'<>\\]+', normalized, re.IGNORECASE):
        if re.search(r"workers\.dev|\.m3u8|\.mp4|\.vtt", u, re.IGNORECASE):
            raw_urls.append(u)

    for b64 in re.findall(r'atob\(\s*["\']([A-Za-z0-9+/=]{16,})["\']\s*\)', iframe_html):
        try:
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore")
            clean = decode_escapes(decoded)
            for u in re.findall(r'https?://[^\s"\'<>\\]+/[^\s"\'<>\\]+', clean, re.IGNORECASE):
                raw_urls.append(u)
        except Exception:
            pass

    for b64, seed, rounds_str in re.findall(
        r'["\']([A-Za-z0-9+/=]{24,})["\']\s*,\s*["\']([0-9a-fA-F]{6,8})["\']\s*,\s*(\d+)',
        iframe_html,
    ):
        dec = decode_lcg_xor(b64, seed, int(rounds_str))
        if dec and re.match(r"^https?://.+/.+", dec):
            raw_urls.append(dec)

    seen = set()
    unique_urls = []
    for u in raw_urls:
        if u not in seen:
            seen.add(u)
            unique_urls.append(u)

    subtitles = []
    direct_candidates = []

    for u in unique_urls:
        if re.search(r"\.vtt(?:$|\?)", u, re.IGNORECASE):
            if u not in subtitles:
                subtitles.append(u)
        elif re.search(r"/m/[^/\s]+$", u, re.IGNORECASE) or re.search(r"/vseg/.+\.jpg(?:$|\?)", u, re.IGNORECASE):
            continue
        elif re.search(r"/p/[^/\s]+$", u, re.IGNORECASE) or re.search(r"\.mp4(?:$|\?)", u, re.IGNORECASE):
            if u not in direct_candidates:
                direct_candidates.append(u)

    return {
        "subtitles": subtitles,
        "candidates": direct_candidates,
    }


def pick_video_url(candidates: list, probed_items: list) -> str:
    if not candidates:
        return ""
    if len(candidates) == 1:
        return candidates[0]

    video_by_mime = []
    unknown_mime = []

    for item in probed_items:
        ctype = item.get("type", "")
        if ctype.startswith("video/"):
            video_by_mime.append(item)
        elif not ctype.startswith("audio/"):
            unknown_mime.append(item)

    if video_by_mime:
        video_by_mime.sort(key=lambda x: x.get("size", 0), reverse=True)
        return video_by_mime[0]["url"]

    pool = unknown_mime if unknown_mime else probed_items
    pool.sort(key=lambda x: x.get("size", 0), reverse=True)

    if pool and pool[0].get("size", 0) > 0:
        return pool[0]["url"]

    return str(candidates[-1])


def parse_release_date(raw_text: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)\s*", "", raw_text).strip()
    for fmt in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def parse_detail_metadata(detail_html: str, fallback: dict) -> dict:
    data = dict(fallback)
    if not detail_html:
        return data

    m_id = re.search(r'data-content-id=["\'](\d+)["\']', detail_html, re.IGNORECASE)
    if m_id:
        data["id"] = m_id.group(1)

    m_votes = re.search(r'"ratingCount"\s*:\s*"(\d+)"', detail_html, re.IGNORECASE)
    if not m_votes:
        m_votes = re.search(r'&quot;total&quot;:(\d+)', detail_html, re.IGNORECASE)
    if m_votes:
        data["imdbVotes"] = int(m_votes.group(1))

    m_trailer = re.search(r'data-mlbd-trailer=["\']([^"\']+)["\']', detail_html, re.IGNORECASE)
    if m_trailer:
        yt = m_trailer.group(1).strip()
        if yt:
            data["triler"] = yt if yt.startswith("http") else f"https://www.youtube.com/watch?v={yt}"

    soup = BeautifulSoup(detail_html, "html.parser")

    h1 = soup.select_one("div.movie-info-view h1")
    if h1:
        clean_title = re.sub(r"\s+", " ", h1.get_text(strip=True))
        if clean_title:
            data["title"] = clean_title

    poster_img = soup.select_one("div.movie-card-view img")
    if poster_img:
        p_src = (poster_img.get("src") or poster_img.get("data-src") or "").strip()
        if p_src and not p_src.startswith("data:image"):
            data["posterUrl"] = p_src
            data["sliderUrl"] = p_src

    story_node = soup.select_one("p.story-text")
    if story_node:
        story = re.sub(r"\s+", " ", story_node.get_text(strip=True))
        if story:
            data["storyline"] = story

    cast_node = soup.select_one("div.mlbd-cast__row a.mlbd-cast__p b")
    if cast_node:
        cast_name = cast_node.get_text(strip=True)
        if cast_name:
            data["director"] = cast_name

    for line in soup.select("p.info-line"):
        txt = re.sub(r"\s+", " ", line.get_text(" ", strip=True))

        if "IMDb:" in txt:
            m = re.search(r"IMDb:\s*([0-9.]+)", txt, re.IGNORECASE)
            if m:
                data["imdbRating"] = m.group(1)
        elif "Genre:" in txt:
            g_raw = re.sub(r"^.*?Genre:\s*", "", txt, flags=re.IGNORECASE).strip()
            if g_raw:
                parts = [p.strip() for p in g_raw.split(",") if p.strip()]
                if parts:
                    data["genre"] = parts
        elif "Language:" in txt:
            l_raw = re.sub(r"^.*?Language:\s*", "", txt, flags=re.IGNORECASE).strip()
            if l_raw:
                data["language"] = l_raw
        elif "Quality:" in txt:
            q_raw = re.sub(r"^.*?Quality:\s*", "", txt, flags=re.IGNORECASE).strip()
            if q_raw:
                data["quality"] = q_raw
        elif "Resolution:" in txt:
            r_raw = re.sub(r"^.*?Resolution:\s*", "", txt, flags=re.IGNORECASE).strip()
            if r_raw:
                r_parts = [p.strip() for p in r_raw.split("|")]
                data["resolution"] = r_parts[0].upper()
        elif "Released:" in txt:
            d_raw = re.sub(r"^.*?Released:\s*", "", txt, flags=re.IGNORECASE).strip()
            parsed_dt = parse_release_date(d_raw)
            if parsed_dt:
                data["releaseDate"] = parsed_dt
        elif "Director:" in txt:
            dir_raw = re.sub(r"^.*?Director:\s*", "", txt, flags=re.IGNORECASE).strip()
            if dir_raw:
                data["director"] = dir_raw

    if not data["releaseDate"]:
        ym = re.search(r"\((\d{4})\)", data["title"])
        if ym:
            data["releaseDate"] = f"{ym.group(1)}-01-01"

    return data


def detect_total_pages(page_html: str, current_page: int) -> int:
    max_page = current_page

    for num_str in re.findall(r"/page/(\d+)", page_html, re.IGNORECASE):
        n = int(num_str)
        if n > max_page:
            max_page = n

    m_jump = re.search(r'class=["\'][^"\']*mlbd-pagejump-input[^"\']*["\'][^>]*max=["\'](\d+)["\']', page_html, re.IGNORECASE)
    if m_jump:
        n = int(m_jump.group(1))
        if n > max_page:
            max_page = n

    m_of = re.search(r"of\s*(?:<[^>]+>)*\s*(\d+)", page_html, re.IGNORECASE)
    if m_of:
        n = int(m_of.group(1))
        if max_page < n < 5000:
            max_page = n

    return max_page


def resolve_active_domain(session: requests.Session, filter_path: str, cookie: str = "") -> str:
    env_domain = os.getenv("BASE_DOMAIN", "").strip().rstrip("/")
    candidates = [env_domain] if env_domain else FALLBACK_DOMAINS

    for domain in candidates:
        res = fetch_single(session, f"{domain}{filter_path}", f"{domain}/", "document", cookie, 15)
        if res["code"] == 200 and "movie-card" in res["body"]:
            log(f"[*] Active domain selected: {domain}")
            return domain

    return candidates[0]


def load_saved_items(file_path: str) -> list:
    if not os.path.isfile(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            return loaded if isinstance(loaded, list) else []
    except Exception:
        return []


def save_ordered_pages(pages_store: dict, initial_existing: list, file_path: str, start_page: int = 1) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(file_path)), exist_ok=True)

    ordered_scraped = []
    scraped_ids = set()

    for page_num in sorted(pages_store.keys()):
        for row in pages_store[page_num]:
            if isinstance(row, dict) and "id" in row:
                row_id = str(row["id"])
                if row_id not in scraped_ids:
                    scraped_ids.add(row_id)
                    ordered_scraped.append(row)

    final_list = []
    seen_ids = set()

    if start_page > 1 and initial_existing and pages_store:
        first_scraped_page = min(pages_store.keys())
        per_page = max(1, len(pages_store[first_scraped_page]))
        prefix_limit = (start_page - 1) * per_page

        for row in initial_existing[:prefix_limit]:
            if isinstance(row, dict) and "id" in row:
                row_id = str(row["id"])
                if row_id not in scraped_ids and row_id not in seen_ids:
                    seen_ids.add(row_id)
                    final_list.append(row)

        for row in ordered_scraped:
            row_id = str(row["id"])
            if row_id not in seen_ids:
                seen_ids.add(row_id)
                final_list.append(row)

        for row in initial_existing[prefix_limit:]:
            if isinstance(row, dict) and "id" in row:
                row_id = str(row["id"])
                if row_id not in seen_ids:
                    seen_ids.add(row_id)
                    final_list.append(row)
    else:
        for row in ordered_scraped:
            row_id = str(row["id"])
            if row_id not in seen_ids:
                seen_ids.add(row_id)
                final_list.append(row)

        for row in initial_existing:
            if isinstance(row, dict) and "id" in row:
                row_id = str(row["id"])
                if row_id not in seen_ids:
                    seen_ids.add(row_id)
                    final_list.append(row)

    tmp_path = file_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(final_list, f, ensure_ascii=False, indent=4)
    os.replace(tmp_path, file_path)

    return len(final_list)


def scrape_single_page(
    session: requests.Session,
    page: int,
    base_domain: str,
    filter_path: str,
    category_label: str,
    custom_cookie: str = "",
) -> dict:
    target_url = f"{base_domain}{filter_path}/page/{page}" if page > 1 else f"{base_domain}{filter_path}"

    list_res = {"body": "", "code": 0, "error": ""}
    for _ in range(2):
        list_res = fetch_single(session, target_url, f"{base_domain}/", "document", custom_cookie, 20)
        if list_res["body"] and list_res["code"] == 200:
            break
        time.sleep(0.8)

    if not list_res["body"] or list_res["code"] != 200:
        err_msg = f"HTTP {list_res['code']}" + (f" - {list_res['error']}" if list_res["error"] else "")
        return {
            "ok": False,
            "page": page,
            "total_pages": page,
            "items": [],
            "with_stream": 0,
            "error": err_msg,
        }

    total_pages = detect_total_pages(list_res["body"], page)
    soup = BeautifulSoup(list_res["body"], "html.parser")

    items = []
    movie_links = {}
    cards = soup.select("div.movie-card")

    for card in cards:
        title_node = card.select_one("a.title")
        img_node = card.select_one("img")
        rating_node = card.select_one("span.rating-badge")
        quality_node = card.select_one("span.quality")
        lang_node = card.select_one("span.language")

        raw_link = title_node.get("href", "").strip() if title_node else ""
        full_link = f"{base_domain}{raw_link}" if (raw_link and not raw_link.startswith("http")) else raw_link

        poster = ""
        if img_node:
            poster = (img_node.get("data-src") or img_node.get("src") or "").strip()

        title = re.sub(r"\s+", " ", title_node.get_text(strip=True)) if title_node else ""
        rating_raw = rating_node.get_text(strip=True) if rating_node else ""
        rating_num = re.sub(r"[^0-9.]", "", rating_raw)

        release_fallback = ""
        ym = re.search(r"\((\d{4})\)", title)
        if ym:
            release_fallback = f"{ym.group(1)}-01-01"

        idx = len(items)
        movie_links[idx] = full_link

        seed_str = full_link if full_link else f"{title}_{idx}"
        fallback_id = str(zlib.crc32(seed_str.encode("utf-8")) & 0xFFFFFFFF)

        items.append({
            "id": fallback_id,
            "title": title,
            "director": "",
            "releaseDate": release_fallback,
            "category": category_label,
            "genre": [],
            "language": lang_node.get_text(strip=True) if lang_node else "",
            "imdbRating": rating_num if rating_num else "0.0",
            "imdbVotes": 0,
            "storyline": "No storyline available.",
            "posterUrl": poster,
            "sliderUrl": poster,
            "sliderStatus": "on",
            "streamUrl": "",
            "downUrl": "",
            "downStatus": "on",
            "status": "active",
            "premium": False,
            "triler": "",
            "quality": quality_node.get_text(strip=True) if quality_node else "HD",
            "resolution": "720P",
            "streamType": "mp4",
            "subtitles": [],
            "headers": {
                "referer": f"{base_domain}/",
                "origin": base_domain,
                "user_agent": USER_AGENT,
                "cookie": "",
                "sec-ch-ua-platform": "Windows",
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "cross-site",
            },
        })

    if not items:
        return {
            "ok": True,
            "page": page,
            "total_pages": page,
            "items": [],
            "with_stream": 0,
            "error": "",
        }

    movie_requests = {
        idx: {"url": link, "referer": target_url}
        for idx, link in movie_links.items()
        if link
    }
    movie_pages = fetch_batch(session, movie_requests, dest="document", max_workers=5, cookie=custom_cookie)

    iframe_urls = {}
    iframe_requests = {}
    for idx, detail_html in movie_pages.items():
        items[idx] = parse_detail_metadata(detail_html, items[idx])
        iframe_src = find_iframe_src(detail_html)
        if iframe_src:
            iframe_url = iframe_src if iframe_src.startswith("http") else f"{base_domain}{iframe_src}"
            iframe_urls[idx] = iframe_url
            iframe_requests[idx] = {
                "url": iframe_url,
                "referer": movie_links[idx],
            }

    iframe_pages = fetch_batch(session, iframe_requests, dest="iframe", max_workers=5, cookie=custom_cookie)

    parsed_streams = {}
    probe_requests = {}

    for idx, iframe_html in iframe_pages.items():
        parsed = parse_iframe_candidates(iframe_html)
        parsed_streams[idx] = parsed
        items[idx]["subtitles"] = parsed["subtitles"]

        if len(parsed["candidates"]) > 1:
            for c_idx, cand_url in enumerate(parsed["candidates"]):
                probe_requests[f"{idx}_{c_idx}"] = {
                    "url": cand_url,
                    "referer": iframe_urls.get(idx, f"{base_domain}/"),
                }

    probed_results = probe_batch(session, probe_requests, max_workers=6)

    with_stream = 0
    for idx, parsed in parsed_streams.items():
        probed_for_movie = []
        if len(parsed["candidates"]) > 1:
            for c_idx in range(len(parsed["candidates"])):
                p_key = f"{idx}_{c_idx}"
                if p_key in probed_results:
                    probed_for_movie.append(probed_results[p_key])

        video_url = pick_video_url(parsed["candidates"], probed_for_movie)
        items[idx]["streamUrl"] = video_url
        items[idx]["downUrl"] = video_url
        if video_url:
            with_stream += 1

    return {
        "ok": True,
        "page": page,
        "total_pages": total_pages,
        "items": items,
        "with_stream": with_stream,
        "error": "",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="MovieLinkBD GitHub Actions Stream Extractor")
    parser.add_argument("--start", type=int, default=int(os.getenv("START_PAGE", "1")), help="Start page")
    parser.add_argument("--end", type=int, default=int(os.getenv("END_PAGE", "0")), help="End page (0 = all pages)")
    parser.add_argument("--delay", type=float, default=float(os.getenv("DELAY_SEC", "2.5")), help="Delay between pages in seconds")
    parser.add_argument("--category", default=DEFAULT_CATEGORY, help="Category label in JSON")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Output JSON file path")
    parser.add_argument("--cookie", default=os.getenv("MLBD_COOKIE", ""), help="Optional Cookie header string")
    args = parser.parse_args()

    session = create_session()
    base_domain = resolve_active_domain(session, FILTER_PATH, args.cookie)

    initial_existing = load_saved_items(args.output)
    pages_store = {}

    start_page = max(1, args.start)
    page = start_page
    end_page = max(0, args.end)
    delay_sec = max(0.5, args.delay)
    consecutive_errors = 0

    log(f"[*] Target Output File: {args.output}")
    log(f"[*] Previously Saved Items: {len(initial_existing)}")
    log(f"[*] Starting extraction from Page {page} (Delay: {delay_sec}s)...")

    while True:
        t0 = time.time()
        res = scrape_single_page(session, page, base_domain, FILTER_PATH, args.category, args.cookie)
        elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            log(f"[!] Page {page} failed ({res['error']}). Retrying once in 2s...")
            time.sleep(2)
            res = scrape_single_page(session, page, base_domain, FILTER_PATH, args.category, args.cookie)
            elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            consecutive_errors += 1
            log(f"[x] Page {page} skipped after retry ({res['error']}).")
            if consecutive_errors >= 5:
                log("[!] 5 consecutive page failures detected. Stopping cleanly to preserve saved data.")
                break
        else:
            consecutive_errors = 0
            count = len(res["items"])
            if count == 0:
                log(f"[✓] Page {page}: 0 items found. Reached end of list.")
                break

            pages_store[page] = res["items"]
            total_saved = save_ordered_pages(pages_store, initial_existing, args.output, start_page)
            log(
                f"[✓] Page {page}/{res['total_pages']} | Movies: {count} | "
                f"Streams: {res['with_stream']} | Total Saved: {total_saved} | Time: {elapsed}s"
            )

            if (end_page > 0 and page >= end_page) or (res["total_pages"] > 0 and page >= res["total_pages"]):
                log("[✓] All target pages completed!")
                break

        page += 1
        time.sleep(delay_sec)


if __name__ == "__main__":
    main()
