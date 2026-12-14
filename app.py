import argparse
import base64
import gzip
import html
import http.cookiejar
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
    "https://movielinkbd.work",
    "https://movielinkbd.shop",
]
FILTER_PATH = "/filter/movies+hindidub"
DEFAULT_CATEGORY = os.getenv("CATEGORY_LABEL", "Hindi Dubbed")
OUTPUT_FILE = os.getenv(
    "OUTPUT_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "handi_dab.json"),
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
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
    cj = http.cookiejar.CookieJar()
    https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
    cookie_handler = urllib.request.HTTPCookieProcessor(cj)
    return urllib.request.build_opener(https_handler, cookie_handler)


def build_headers(
    referer: str = "",
    is_iframe: bool = False,
    cookie: str = "",
    real_user: bool = False,
) -> dict:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "max-age=0" if real_user else "no-cache",
        "Upgrade-Insecure-Requests": "1",
        "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
    }
    if not real_user:
        headers["Pragma"] = "no-cache"

    if referer:
        headers["Referer"] = referer

    if is_iframe:
        headers["Sec-Fetch-Dest"] = "iframe"
        headers["Sec-Fetch-Mode"] = "navigate"
        headers["Sec-Fetch-Site"] = "same-origin"
    else:
        headers["Sec-Fetch-Dest"] = "document"
        headers["Sec-Fetch-Mode"] = "navigate"
        headers["Sec-Fetch-Site"] = "same-origin" if referer else "none"
        if real_user:
            headers["Sec-Fetch-User"] = "?1"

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


def http_get(
    opener: urllib.request.OpenerDirector,
    url: str,
    referer: str = "",
    is_iframe: bool = False,
    cookie: str = "",
    timeout: int = 25,
    real_user: bool = False,
) -> dict:
    req = urllib.request.Request(
        url,
        headers=build_headers(referer=referer, is_iframe=is_iframe, cookie=cookie, real_user=real_user),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = resp.getcode() or 200
            raw = resp.read()
            encoding = resp.headers.get("Content-Encoding", "")
            body = decode_response_bytes(raw, encoding)
            return {
                "code": code,
                "body": body,
                "error": "",
            }
    except urllib.error.HTTPError as exc:
        return {
            "code": exc.code,
            "body": "",
            "error": str(exc.reason),
        }
    except Exception as exc:
        return {
            "code": 0,
            "body": "",
            "error": str(exc),
        }


def probe_media_url(opener: urllib.request.OpenerDirector, url: str, referer: str) -> dict:
    info = {"url": url, "type": "", "size": 0}
    parsed_ref = urllib.parse.urlparse(referer)
    origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}" if parsed_ref.netloc else ""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Accept": "*/*",
        "Range": "bytes=0-0",
        "Sec-Fetch-Dest": "video",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }
    if origin:
        headers["Origin"] = origin

    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=15) as resp:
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


def safe_b64decode(b64_str: str) -> bytes:
    cleaned = re.sub(r"\s+", "", b64_str)
    pad = len(cleaned) % 4
    if pad:
        cleaned += "=" * (4 - pad)
    try:
        return base64.b64decode(cleaned)
    except Exception:
        return b""


def decode_lcg_xor(b64_str: str, hex_seed: str, rounds: int = 300) -> str:
    try:
        x = int(hex_seed, 16) & 0xFFFFFFFF
        for _ in range(rounds):
            x = (x * 1103515245 + 12345) & 0xFFFFFFFF

        raw = safe_b64decode(b64_str)
        if not raw:
            return ""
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
        r'<iframe[^>]+id=["\']mlbdHdFrame["\'][^>]+(?:data-src|src)=["\']([^"\']+)["\']',
        r'<iframe[^>]+(?:data-src|src)=["\']([^"\']+)["\'][^>]+id=["\']mlbdHdFrame["\']',
        r'<iframe[^>]+(?:data-src|src)=["\']((?:https?://[^"\']+)?/p/[^"\']+)["\']',
        r'["\']((?:https?://[^"\']+)?/p/[A-Za-z0-9_-]{20,})["\']',
    ]
    for pat in patterns:
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
            return html.unescape(m.group(1).strip())
    return ""


def extract_and_classify_streams(
    opener: urllib.request.OpenerDirector,
    iframe_html: str,
    iframe_url: str,
) -> dict:
    raw_urls = []
    normalized = decode_escapes(iframe_html)

    for u in re.findall(r'https?://[^\s"\'<>\\]+/[^\s"\'<>\\]+', normalized, re.IGNORECASE):
        if re.search(r"workers\.dev|\.m3u8|\.mp4|\.mkv|\.webm|\.vtt|fsl-cdn", u, re.IGNORECASE):
            raw_urls.append(u)

    for b64 in re.findall(r'atob\(\s*["\']([A-Za-z0-9+/=_-]{16,})["\']\s*\)', iframe_html):
        raw_bytes = safe_b64decode(b64)
        if raw_bytes:
            decoded = raw_bytes.decode("utf-8", errors="ignore")
            clean = decode_escapes(decoded)
            for u in re.findall(r'https?://[^\s"\'<>\\]+', clean, re.IGNORECASE):
                raw_urls.append(u)

    for b64, seed, rounds_str in re.findall(
        r'["\']([A-Za-z0-9+/=_-]{24,})["\']\s*,\s*["\']([0-9a-fA-F]{6,8})["\']\s*,\s*(\d+)',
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
    has_hls = False

    for u in unique_urls:
        if re.search(r"\.vtt(?:$|\?)", u, re.IGNORECASE):
            if u not in subtitles:
                subtitles.append(u)
        elif re.search(r"/m/[^/\s]+$", u, re.IGNORECASE) or re.search(r"\.m3u8(?:$|\?)", u, re.IGNORECASE):
            has_hls = True
            continue
        elif re.search(r"/vseg/.+\.jpg(?:$|\?)", u, re.IGNORECASE):
            continue
        elif re.search(r"/p/[^/\s]+$", u, re.IGNORECASE) or re.search(r"\.(?:mp4|mkv|webm)(?:$|\?)", u, re.IGNORECASE):
            if u not in direct_candidates:
                direct_candidates.append(u)

    video = ""
    if len(direct_candidates) == 1:
        video = direct_candidates[0]
    elif len(direct_candidates) > 1:
        probed = [probe_media_url(opener, cand, iframe_url) for cand in direct_candidates]

        video_by_mime = []
        unknown_mime = []

        for item in probed:
            ctype = item["type"]
            if ctype.startswith("audio/"):
                continue
            elif ctype.startswith("video/"):
                video_by_mime.append(item)
            else:
                unknown_mime.append(item)

        if video_by_mime:
            video_by_mime.sort(key=lambda x: x["size"], reverse=True)
            video = video_by_mime[0]["url"]
        else:
            pool = unknown_mime if unknown_mime else probed
            pool.sort(key=lambda x: x["size"], reverse=True)
            if pool and pool[0]["size"] > 0:
                video = pool[0]["url"]
            else:
                video = direct_candidates[-1]

    return {
        "video": video,
        "subtitles": subtitles,
        "has_hls": has_hls,
        "candidate_count": len(direct_candidates),
        "raw_url_count": len(unique_urls),
    }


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


def process_single_movie(
    item: dict,
    movie_url: str,
    base_domain: str,
    custom_cookie: str = "",
) -> dict:
    if not movie_url:
        return item

    current_item = dict(item)
    parsed_movie = urllib.parse.urlparse(movie_url)
    movie_host = f"{parsed_movie.scheme}://{parsed_movie.netloc}" if parsed_movie.netloc else base_domain

    movie_opener = create_opener()
    page_res = http_get(movie_opener, movie_url, referer="", is_iframe=False, cookie=custom_cookie, timeout=25)
    if not page_res["body"] or page_res["code"] != 200:
        return current_item

    current_item = parse_detail_metadata(page_res["body"], current_item)
    iframe_src = find_iframe_src(page_res["body"])
    if not iframe_src:
        return current_item

    iframe_url = iframe_src if iframe_src.startswith("http") else f"{movie_host}{iframe_src}"
    iframe_res = http_get(movie_opener, iframe_url, referer=movie_url, is_iframe=True, cookie=custom_cookie, timeout=25)
    if not iframe_res["body"] or iframe_res["code"] != 200:
        return current_item

    stream_data = extract_and_classify_streams(movie_opener, iframe_res["body"], iframe_url)
    if stream_data["subtitles"]:
        current_item["subtitles"] = stream_data["subtitles"]
    if stream_data["video"]:
        current_item["streamUrl"] = stream_data["video"]
        current_item["downUrl"] = stream_data["video"]

    return current_item


def extract_html_title(raw_html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    return re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()[:100]


def fetch_as_real_user(
    item: dict,
    movie_url: str,
    listing_url: str,
    base_domain: str,
    custom_cookie: str = "",
) -> tuple:
    """
    Simulates a single real user browsing session:
    1. Visits the listing/category page first to receive natural session cookies.
    2. Navigates to the movie detail page with full Sec-CH-UA + Referer headers.
    3. Loads the embedded /p/<token> player iframe with iframe fetch headers.
    4. Decodes and probes direct video links.
    Returns (updated_item, failure_reason_or_empty_str).
    """
    if not movie_url:
        return item, "Missing movie detail URL on card"

    current_item = dict(item)
    parsed_movie = urllib.parse.urlparse(movie_url)
    movie_path = parsed_movie.path or ""
    if parsed_movie.query:
        movie_path += "?" + parsed_movie.query

    candidate_domains = [base_domain] + [d for d in FALLBACK_DOMAINS if d != base_domain]
    last_reason = "Unknown error"

    for domain in candidate_domains:
        target_movie_url = f"{domain}{movie_path}" if movie_path.startswith("/") else movie_url
        target_list_url = listing_url if listing_url.startswith(domain) else f"{domain}{FILTER_PATH}"

        user_opener = create_opener()

        # Step 1: Visit category/listing page like a real user to warm up session & cookies
        http_get(
            user_opener,
            target_list_url,
            referer=f"{domain}/",
            is_iframe=False,
            cookie=custom_cookie,
            timeout=25,
            real_user=True,
        )
        time.sleep(1.2)

        # Step 2: Click/navigate into the movie detail page
        page_res = http_get(
            user_opener,
            target_movie_url,
            referer=target_list_url,
            is_iframe=False,
            cookie=custom_cookie,
            timeout=25,
            real_user=True,
        )

        if page_res["code"] != 200 or not page_res["body"]:
            err_detail = f" ({page_res['error']})" if page_res["error"] else ""
            last_reason = f"Movie page failed on {domain} -> HTTP {page_res['code']}{err_detail}"
            time.sleep(1.0)
            continue

        current_item = parse_detail_metadata(page_res["body"], current_item)

        # Step 3: Locate player iframe inside movie detail page
        iframe_src = find_iframe_src(page_res["body"])
        if not iframe_src:
            page_title = extract_html_title(page_res["body"])
            is_upcoming = bool(re.search(r"upcoming|coming\s*soon|trailer\s*only", page_res["body"], re.IGNORECASE))
            if is_upcoming:
                last_reason = f"No player iframe found on {domain} (Upcoming / No stream uploaded yet; page title: '{page_title}')"
            else:
                last_reason = f"No player iframe (#mlbdHdFrame or /p/) found in HTML on {domain} (len={len(page_res['body'])}, title='{page_title}')"
            time.sleep(1.0)
            continue

        time.sleep(1.0)

        # Step 4: Load the player iframe as a browser iframe request
        iframe_url = iframe_src if iframe_src.startswith("http") else f"{domain}{iframe_src}"
        iframe_res = http_get(
            user_opener,
            iframe_url,
            referer=target_movie_url,
            is_iframe=True,
            cookie=custom_cookie,
            timeout=25,
            real_user=True,
        )

        if iframe_res["code"] != 200 or not iframe_res["body"]:
            err_detail = f" ({iframe_res['error']})" if iframe_res["error"] else ""
            last_reason = f"Player iframe failed on {domain} -> HTTP {iframe_res['code']}{err_detail} [iframe={iframe_url}]"
            time.sleep(1.0)
            continue

        # Step 5: Decode and classify stream links inside iframe
        stream_data = extract_and_classify_streams(user_opener, iframe_res["body"], iframe_url)
        if stream_data["subtitles"]:
            current_item["subtitles"] = stream_data["subtitles"]

        if stream_data["video"]:
            current_item["streamUrl"] = stream_data["video"]
            current_item["downUrl"] = stream_data["video"]
            return current_item, ""

        if stream_data["has_hls"] and stream_data["candidate_count"] == 0:
            last_reason = (
                f"Iframe loaded on {domain} (len={len(iframe_res['body'])}) but only HLS/m3u8 stream exists "
                f"(no direct MP4/fsl-cdn link available)"
            )
            # No need to try other mirrors if the player genuinely only has HLS
            break
        else:
            snippet = re.sub(r"\s+", " ", iframe_res["body"]).strip()[:180]
            last_reason = (
                f"Iframe loaded on {domain} (len={len(iframe_res['body'])}) but 0 direct video URLs decoded "
                f"(raw_urls={stream_data['raw_url_count']}) | snippet: {snippet}"
            )
            time.sleep(1.0)

    return current_item, last_reason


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


def resolve_active_domain(
    filter_path: str,
    cookie: str = "",
    exclude_domain: str = "",
) -> str:
    env_domain = os.getenv("BASE_DOMAIN", "").strip().rstrip("/")
    candidates = ([env_domain] if env_domain else []) + [
        d for d in FALLBACK_DOMAINS if d != env_domain and d != exclude_domain
    ]

    for domain in candidates:
        opener = create_opener()
        res = http_get(opener, f"{domain}{filter_path}", referer=f"{domain}/", is_iframe=False, cookie=cookie, timeout=15)
        if res["code"] == 200 and "movie-card" in res["body"]:
            log(f"[*] Active domain selected: {domain}")
            return domain

    return candidates[0] if candidates else FALLBACK_DOMAINS[0]


def load_saved_items(file_path: str) -> list:
    if not os.path.isfile(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            return loaded if isinstance(loaded, list) else []
    except Exception:
        return []


def save_ordered_pages(
    pages_store: dict,
    initial_existing: list,
    file_path: str,
    start_page: int = 1,
    excluded_ids: set = None,
) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(file_path)), exist_ok=True)
    excluded_ids = excluded_ids or set()

    ordered_scraped = []
    scraped_ids = set()

    for page_num in sorted(pages_store.keys()):
        for row in pages_store[page_num]:
            if not isinstance(row, dict) or "id" not in row:
                continue
            row_id = str(row["id"])
            if row_id in excluded_ids or not row.get("streamUrl"):
                continue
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
            if not isinstance(row, dict) or "id" not in row:
                continue
            row_id = str(row["id"])
            if row_id in excluded_ids or not row.get("streamUrl"):
                continue
            if row_id not in scraped_ids and row_id not in seen_ids:
                seen_ids.add(row_id)
                final_list.append(row)

        for row in ordered_scraped:
            row_id = str(row["id"])
            if row_id not in seen_ids:
                seen_ids.add(row_id)
                final_list.append(row)

        for row in initial_existing[prefix_limit:]:
            if not isinstance(row, dict) or "id" not in row:
                continue
            row_id = str(row["id"])
            if row_id in excluded_ids or not row.get("streamUrl"):
                continue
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
            if not isinstance(row, dict) or "id" not in row:
                continue
            row_id = str(row["id"])
            if row_id in excluded_ids or not row.get("streamUrl"):
                continue
            if row_id not in seen_ids:
                seen_ids.add(row_id)
                final_list.append(row)

    tmp_path = file_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(final_list, f, ensure_ascii=False, indent=4)
    os.replace(tmp_path, file_path)

    return len(final_list)


def scrape_single_page(
    page: int,
    base_domain: str,
    filter_path: str,
    category_label: str,
    custom_cookie: str = "",
) -> dict:
    target_url = f"{base_domain}{filter_path}/page/{page}" if page > 1 else f"{base_domain}{filter_path}"

    list_res = {"body": "", "code": 0, "error": ""}
    for attempt in range(3):
        list_opener = create_opener()
        list_res = http_get(
            list_opener,
            target_url,
            referer=f"{base_domain}/",
            is_iframe=False,
            cookie=custom_cookie,
            timeout=25,
            real_user=True,
        )
        if list_res["body"] and list_res["code"] == 200:
            break
        if list_res["code"] == 404:
            break
        time.sleep(3.0 * (attempt + 1))

    if list_res["code"] == 404:
        return {
            "ok": True,
            "code": 404,
            "page": page,
            "total_pages": max(1, page - 1),
            "raw_count": 0,
            "items": [],
            "failed_ids": set(),
            "with_stream": 0,
            "error": "",
        }

    if not list_res["body"] or list_res["code"] != 200:
        err_msg = f"HTTP {list_res['code']}" + (f" - {list_res['error']}" if list_res["error"] else "")
        return {
            "ok": False,
            "code": list_res["code"],
            "page": page,
            "total_pages": page,
            "raw_count": 0,
            "items": [],
            "failed_ids": set(),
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

    raw_count = len(items)
    if raw_count == 0:
        return {
            "ok": True,
            "code": 200,
            "page": page,
            "total_pages": max(1, page - 1),
            "raw_count": 0,
            "items": [],
            "failed_ids": set(),
            "with_stream": 0,
            "error": "",
        }

    # First pass: parallel fetch for speed
    with ThreadPoolExecutor(max_workers=3) as executor:
        future_to_idx = {
            executor.submit(
                process_single_movie,
                items[idx],
                movie_links[idx],
                base_domain,
                custom_cookie,
            ): idx
            for idx in range(raw_count)
        }
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                items[idx] = future.result()
            except Exception:
                pass

    # Second pass: single real-user sequential fallback for any movie missing streamUrl
    missing_indices = [idx for idx, it in enumerate(items) if not it.get("streamUrl")]
    if missing_indices:
        log(f"    [~] Page {page}: {len(missing_indices)} movies missed stream in batch pass. Retrying 1-by-1 as real user...")
        for idx in missing_indices:
            movie_url = movie_links.get(idx, "")
            updated_item, fail_reason = fetch_as_real_user(
                items[idx],
                movie_url,
                target_url,
                base_domain,
                custom_cookie,
            )
            items[idx] = updated_item
            if updated_item.get("streamUrl"):
                log(f"    [+] Recovered (Real-User): {updated_item['title']}")
            else:
                log(
                    f"    [!] SKIPPED (Not saved to JSON): {updated_item['title']} | "
                    f"URL: {movie_url} | Reason: {fail_reason}"
                )

    valid_items = []
    failed_ids = set()
    for it in items:
        if it.get("streamUrl"):
            valid_items.append(it)
        else:
            failed_ids.add(str(it["id"]))

    return {
        "ok": True,
        "code": 200,
        "page": page,
        "total_pages": total_pages,
        "raw_count": raw_count,
        "items": valid_items,
        "failed_ids": failed_ids,
        "with_stream": len(valid_items),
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

    base_domain = resolve_active_domain(FILTER_PATH, args.cookie)

    initial_existing = load_saved_items(args.output)
    pages_store = {}
    all_failed_ids = set()

    start_page = max(1, args.start)
    page = start_page
    end_page = max(0, args.end)
    delay_sec = max(1.5, args.delay)
    consecutive_errors = 0

    log(f"[*] Target Output File: {args.output}")
    log(f"[*] Previously Saved Items: {len(initial_existing)}")
    log(f"[*] Starting extraction from Page {page} (Delay: {delay_sec}s)...")

    while True:
        t0 = time.time()
        res = scrape_single_page(page, base_domain, FILTER_PATH, args.category, args.cookie)
        elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            log(f"[!] Page {page} failed ({res['error']}). Switching mirror & cooling down 8s...")
            time.sleep(8)
            alt_domain = resolve_active_domain(FILTER_PATH, args.cookie, exclude_domain=base_domain)
            if alt_domain:
                base_domain = alt_domain
            res = scrape_single_page(page, base_domain, FILTER_PATH, args.category, args.cookie)
            elapsed = round(time.time() - t0, 2)

        if not res["ok"]:
            consecutive_errors += 1
            log(f"[x] Page {page} skipped after retry ({res['error']}).")
            if consecutive_errors >= 5:
                log("[!] 5 consecutive page failures detected. Stopping cleanly to preserve saved data.")
                break
        else:
            consecutive_errors = 0
            if res["raw_count"] == 0:
                log(f"[✓] Page {page}: 0 items found. Reached end of list.")
                break

            pages_store[page] = res["items"]
            all_failed_ids.update(res["failed_ids"])
            total_saved = save_ordered_pages(
                pages_store,
                initial_existing,
                args.output,
                start_page=start_page,
                excluded_ids=all_failed_ids,
            )
            total_label = res["total_pages"] if res["total_pages"] > page else "?"
            log(
                f"[✓] Page {page}/{total_label} | Movies: {res['raw_count']} | "
                f"Saved Streams: {res['with_stream']} | Total Saved: {total_saved} | Time: {elapsed}s"
            )

            if end_page > 0 and page >= end_page:
                log("[✓] Target end page completed!")
                break

        page += 1
        time.sleep(delay_sec)


if __name__ == "__main__":
    main()
