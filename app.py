import argparse
import base64
import gzip
import html
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html.parser import HTMLParser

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

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img",
    "input", "link", "meta", "param", "source", "track", "wbr",
}

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE


def log(msg: str) -> None:
    print(msg, flush=True)


class MiniNode:
    def __init__(self, tag: str, attrs: dict = None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.parent = parent
        self.children = []

    def has_class(self, class_name: str) -> bool:
        classes = self.attrs.get("class", "").split()
        return class_name in classes

    def get(self, attr: str, default=None):
        return self.attrs.get(attr, default)

    def get_text(self, sep: str = "", strip: bool = False) -> str:
        parts = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif isinstance(child, MiniNode):
                parts.append(child.get_text(sep=sep, strip=False))
        text = sep.join(parts)
        return text.strip() if strip else text

    def find_all(self, tag: str = None, class_name: str = None) -> list:
        matches = []
        for child in self.children:
            if isinstance(child, MiniNode):
                tag_ok = (tag is None) or (child.tag == tag)
                cls_ok = (class_name is None) or child.has_class(class_name)
                if tag_ok and cls_ok:
                    matches.append(child)
                matches.extend(child.find_all(tag=tag, class_name=class_name))
        return matches

    def find(self, tag: str = None, class_name: str = None):
        for child in self.children:
            if isinstance(child, MiniNode):
                tag_ok = (tag is None) or (child.tag == tag)
                cls_ok = (class_name is None) or child.has_class(class_name)
                if tag_ok and cls_ok:
                    return child
                found = child.find(tag=tag, class_name=class_name)
                if found is not None:
                    return found
        return None


class MiniDOMParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = MiniNode("document")
        self.current = self.root

    def handle_starttag(self, tag: str, attrs: list) -> None:
        t = tag.lower()
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = MiniNode(t, attr_dict, self.current)
        self.current.children.append(node)
        if t not in VOID_TAGS:
            self.current = node

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        curr = self.current
        while curr is not None and curr.parent is not None:
            if curr.tag == t:
                self.current = curr.parent
                return
            curr = curr.parent

    def handle_data(self, data: str) -> None:
        self.current.children.append(data)


def parse_html(raw_html: str) -> MiniNode:
    parser = MiniDOMParser()
    parser.feed(raw_html)
    parser.close()
    return parser.root


def create_opener() -> urllib.request.OpenerDirector:
    https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
    return urllib.request.build_opener(https_handler)


def build_headers(referer: str = "", dest: str = "document", site: str = "same-origin", cookie: str = "") -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        "Accept-Encoding": "gzip, deflate",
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


def decode_response_bytes(raw: bytes, encoding: str) -> str:
    enc = (encoding or "").lower()
    try:
        if "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:
        pass
    return raw.decode("utf-8", errors="replace")


def fetch_single(
    opener: urllib.request.OpenerDirector,
    url: str,
    referer: str = "",
    dest: str = "document",
    cookie: str = "",
    timeout: int = 22,
) -> dict:
    req = urllib.request.Request(url, headers=build_headers(referer, dest, "same-origin", cookie))
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = resp.getcode() or 200
            raw = resp.read()
            encoding = resp.headers.get("Content-Encoding", "")
            body = decode_response_bytes(raw, encoding)
            return {
                "body": body,
                "code": code,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        return {
            "body": "",
            "code": exc.code,
            "error": str(exc.reason),
        }
    except Exception as exc:
        return {
            "body": "",
            "code": 0,
            "error": str(exc),
        }


def fetch_batch(
    opener: urllib.request.OpenerDirector,
    requests_map: dict,
    dest: str = "document",
    max_workers: int = 3,
    cookie: str = "",
) -> dict:
    if not requests_map:
        return {}

    results = {}
    items_list = list(requests_map.items())

    for i in range(0, len(items_list), max_workers):
        chunk = dict(items_list[i : i + max_workers])
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_key = {
                executor.submit(
                    fetch_single,
                    opener,
                    req["url"],
                    req.get("referer", ""),
                    dest,
                    cookie,
                    22,
                ): key
                for key, req in chunk.items()
            }
            for future in as_completed(future_to_key):
                key = future_to_key[future]
                try:
                    res = future.result()
                    results[key] = res["body"]
                except Exception:
                    results[key] = ""
        time.sleep(0.2)

    for key, req in requests_map.items():
        if not results.get(key):
            time.sleep(0.5)
            retry = fetch_single(opener, req["url"], req.get("referer", ""), dest, cookie, 22)
            results[key] = retry["body"]

    return results


def probe_single_item(opener: urllib.request.OpenerDirector, url: str, referer: str = "") -> dict:
    info = {"url": url, "type": "", "size": 0}
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Accept": "*/*",
        "Range": "0-0",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=12) as resp:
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
            resp.read(1)
    except Exception:
        pass
    return info


def probe_batch(opener: urllib.request.OpenerDirector, requests_map: dict, max_workers: int = 4) -> dict:
    if not requests_map:
        return {}

    meta = {}
    items_list = list(requests_map.items())

    for i in range(0, len(items_list), max_workers):
        chunk = dict(items_list[i : i + max_workers])
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_key = {
                executor.submit(probe_single_item, opener, req["url"], req.get("referer", "")): key
                for key, req in chunk.items()
            }
            for future in as_completed(future_to_key):
                key = future_to_key[future]
                try:
                    meta[key] = future.result()
                except Exception:
                    meta[key] = {"url": chunk[key]["url"], "type": "", "size": 0}
        time.sleep(0.15)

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

    doc = parse_html(detail_html)

    info_view = doc.find("div", "movie-info-view")
    h1 = info_view.find("h1") if info_view else None
    if h1:
        clean_title = re.sub(r"\s+", " ", h1.get_text(strip=True))
        if clean_title:
            data["title"] = clean_title

    card_view = doc.find("div", "movie-card-view")
    poster_img = card_view.find("img") if card_view else None
    if poster_img:
        p_src = (poster_img.get("src") or poster_img.get("data-src") or "").strip()
        if p_src and not p_src.startswith("data:image"):
            data["posterUrl"] = p_src
            data["sliderUrl"] = p_src

    story_node = doc.find("p", "story-text")
    if story_node:
        story = re.sub(r"\s+", " ", story_node.get_text(strip=True))
        if story:
            data["storyline"] = story

    cast_row = doc.find("div", "mlbd-cast__row")
    cast_p = cast_row.find("a", "mlbd-cast__p") if cast_row else None
    cast_node = cast_p.find("b") if cast_p else None
    if cast_node:
        cast_name = cast_node.get_text(strip=True)
        if cast_name:
            data["director"] = cast_name

    for line in doc.find_all("p", "info-line"):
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
        if max_page < n < 5000:
            max_page = n

    m_jump = re.search(
        r'class=["\'][^"\']*mlbd-pagejump-input[^"\']*["\'][^>]*max=["\'](\d+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if m_jump:
        n = int(m_jump.group(1))
        if max_page < n < 5000:
            max_page = n

    m_of = re.search(r"of\s*(?:<[^>]+>)*\s*(\d+)", page_html, re.IGNORECASE)
    if m_of:
        n = int(m_of.group(1))
        if max_page < n < 5000:
            max_page = n

    return max_page


def resolve_active_domain(opener: urllib.request.OpenerDirector, filter_path: str, cookie: str = "") -> str:
    env_domain = os.getenv("BASE_DOMAIN", "").strip().rstrip("/")
    candidates = [env_domain] if env_domain else FALLBACK_DOMAINS

    for domain in candidates:
        res = fetch_single(opener, f"{domain}{filter_path}", f"{domain}/", "document", cookie, 15)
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

    existing_map = {}
    for row in initial_existing:
        if isinstance(row, dict) and "id" in row:
            existing_map[str(row["id"])] = row

    ordered_scraped = []
    scraped_ids = set()

    for page_num in sorted(pages_store.keys()):
        for row in pages_store[page_num]:
            if isinstance(row, dict) and "id" in row:
                row_id = str(row["id"])
                if not row.get("streamUrl") and row_id in existing_map and existing_map[row_id].get("streamUrl"):
                    row["streamUrl"] = existing_map[row_id]["streamUrl"]
                    row["downUrl"] = existing_map[row_id].get("downUrl") or existing_map[row_id]["streamUrl"]
                    if not row.get("subtitles") and existing_map[row_id].get("subtitles"):
                        row["subtitles"] = existing_map[row_id]["subtitles"]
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
    opener: urllib.request.OpenerDirector,
    page: int,
    base_domain: str,
    filter_path: str,
    category_label: str,
    custom_cookie: str = "",
) -> dict:
    target_url = f"{base_domain}{filter_path}/page/{page}" if page > 1 else f"{base_domain}{filter_path}"

    list_res = {"body": "", "code": 0, "error": ""}
    for attempt in range(2):
        list_res = fetch_single(opener, target_url, f"{base_domain}/", "document", custom_cookie, 22)
        if list_res["body"] and list_res["code"] == 200:
            break
        if attempt == 0:
            time.sleep(3.0 if list_res["code"] in (400, 403, 429) else 1.0)

    if not list_res["body"] or list_res["code"] != 200:
        err_msg = f"HTTP {list_res['code']}" + (f" - {list_res['error']}" if list_res["error"] else "")
        return {
            "ok": False,
            "code": list_res["code"],
            "page": page,
            "total_pages": page,
            "items": [],
            "with_stream": 0,
            "error": err_msg,
        }

    total_pages = detect_total_pages(list_res["body"], page)
    doc = parse_html(list_res["body"])

    items = []
    movie_links = {}
    cards = doc.find_all("div", "movie-card")

    for card in cards:
        title_node = card.find("a", "title")
        img_node = card.find("img")
        rating_node = card.find("span", "rating-badge")
        quality_node = card.find("span", "quality")
        lang_node = card.find("span", "language")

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
            "code": 200,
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
    movie_pages = fetch_batch(opener, movie_requests, dest="document", max_workers=3, cookie=custom_cookie)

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

    iframe_pages = fetch_batch(opener, iframe_requests, dest="iframe", max_workers=3, cookie=custom_cookie)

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

    probed_results = probe_batch(opener, probe_requests, max_workers=4)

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
        "code": 200,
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
    parser.add_argument("--delay", type=float, default=float(os.getenv("DELAY_SEC", "3.5")), help="Delay between pages in seconds")
    parser.add_argument("--category", default=DEFAULT_CATEGORY, help="Category label in JSON")
    parser.add_argument("--output", default=OUTPUT_FILE, help="Output JSON file path")
    parser.add_argument("--cookie", default=os.getenv("MLBD_COOKIE", ""), help="Optional Cookie header string")
    args = parser.parse_args()

    opener = create_opener()
    base_domain = resolve_active_domain(opener, FILTER_PATH, args.cookie)

    initial_existing = load_saved_items(args.output)
    pages_store = {}

    start_page = max(1, args.start)
    page = start_page
    end_page = max(0, args.end)
    delay_sec = max(1.0, args.delay)
    consecutive_errors = 0

    log(f"[*] Target Output File: {args.output}")
    log(f"[*] Previously Saved Items: {len(initial_existing)}")
    log(f"[*] Starting extraction from Page {page} (Delay: {delay_sec}s)...")

    while True:
        t0 = time.time()
        res = scrape_single_page(opener, page, base_domain, FILTER_PATH, args.category, args.cookie)
        elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            if page > 1 and res["code"] == 400:
                alt_domain = resolve_active_domain(opener, FILTER_PATH, args.cookie)
                if alt_domain != base_domain:
                    base_domain = alt_domain
                    res = scrape_single_page(opener, page, base_domain, FILTER_PATH, args.category, args.cookie)
                    elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            if page > 1 and res["code"] == 400:
                log(f"[✓] Page {page} returned HTTP 400 (end of available pages). Stopping cleanly.")
                break

            log(f"[!] Page {page} failed ({res['error']}). Cooling down 8s and retrying...")
            time.sleep(8)
            opener = create_opener()
            res = scrape_single_page(opener, page, base_domain, FILTER_PATH, args.category, args.cookie)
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
            total_label = res["total_pages"] if res["total_pages"] > page else "?"
            log(
                f"[✓] Page {page}/{total_label} | Movies: {count} | "
                f"Streams: {res['with_stream']} | Total Saved: {total_saved} | Time: {elapsed}s"
            )

            if end_page > 0 and page >= end_page:
                log("[✓] Target end page completed!")
                break

        page += 1
        time.sleep(delay_sec)


if __name__ == "__main__":
    main()
