import html
import io
import os
import queue
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Tuple

import feedparser
import requests
from google import genai
from PIL import Image, ImageDraw, ImageFont

VN_TZ = timezone(timedelta(hours=7))

RSS_FEEDS: Dict[str, List[Dict[str, str]]] = {
    "Tài chính - Chứng khoán - Vĩ mô": [
        {"name": "CafeF - Tài chính Ngân hàng", "url": "https://cafef.vn/tai-chinh-ngan-hang.rss"},
        {"name": "CafeF - Chứng khoán", "url": "https://cafef.vn/thi-truong-chung-khoan.rss"},
        {"name": "VnEconomy - Tài chính", "url": "https://vneconomy.vn/tai-chinh.rss"},
        {"name": "VnEconomy - Chứng khoán", "url": "https://vneconomy.vn/chung-khoan.rss"},
        {"name": "Vietstock - Chứng khoán", "url": "https://vietstock.vn/144/chung-khoan.rss"},
        {"name": "Báo Đầu Tư - Tài chính", "url": "https://baodautu.vn/dau-tu-tai-chinh.rss"},
        {"name": "VnExpress - Kinh doanh", "url": "https://vnexpress.net/rss/kinh-doanh.rss"},
    ],
    "Bất động sản": [
        {"name": "CafeF - Bất động sản", "url": "https://cafef.vn/bat-dong-san.rss"},
        {"name": "VnEconomy - Bất động sản", "url": "https://vneconomy.vn/bat-dong-san.rss"},
        {"name": "Báo Đầu Tư - Địa ốc", "url": "https://baodautu.vn/thi-truong-dia-oc.rss"},
    ],
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}

MAX_ITEMS_PER_FEED = 8
MAX_HOURS_LOOKBACK = 28
TELEGRAM_CHUNK_LIMIT = 4000
BRAND_SIGNATURE = os.getenv("BRAND_SIGNATURE", "tinhothalong").strip() or "tinhothalong"


def clean_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_entry_time(entry) -> datetime | None:
    if entry.get("published_parsed"):
        return datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
    if entry.get("updated_parsed"):
        return datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
    raw_date = entry.get("published") or entry.get("updated")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def interleave_by_source(items: List[Dict[str, str]], limit: int = 10) -> List[Dict[str, str]]:
    """Trộn đều bài từ nhiều báo khác nhau thay vì dồn hết từ 1 nguồn."""
    buckets: Dict[str, List[Dict[str, str]]] = {}
    for item in items:
        buckets.setdefault(item["source"], []).append(item)

    result: List[Dict[str, str]] = []
    sources = list(buckets.keys())
    idx = 0
    while len(result) < limit and sources:
        active = False
        for src in sources:
            if idx < len(buckets[src]):
                result.append(buckets[src][idx])
                active = True
                if len(result) >= limit:
                    break
        if not active:
            break
        idx += 1
    return result


def fetch_news() -> Dict[str, List[Dict[str, str]]]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=MAX_HOURS_LOOKBACK)
    seen_links = set()
    seen_titles = set()
    results: Dict[str, List[Dict[str, str]]] = {}

    for category, feeds in RSS_FEEDS.items():
        items: List[Dict[str, str]] = []
        for feed_info in feeds:
            source = feed_info["name"]
            url = feed_info["url"]
            try:
                resp = requests.get(url, headers=HEADERS, timeout=15)
                resp.raise_for_status()
                parsed = feedparser.parse(resp.content)
            except Exception as exc:
                print(f"[WARN] Không lấy được RSS {source} ({url}): {exc}", file=sys.stderr, flush=True)
                continue

            count = 0
            for entry in parsed.entries:
                if count >= MAX_ITEMS_PER_FEED:
                    break
                title = clean_html(entry.get("title", ""))
                link = (entry.get("link") or "").strip()
                if not title or not link:
                    continue

                norm_title = re.sub(r"\W+", " ", title.lower()).strip()
                if link in seen_links or norm_title in seen_titles:
                    continue

                pub_dt = parse_entry_time(entry)
                if pub_dt and pub_dt < cutoff:
                    continue

                summary = clean_html(entry.get("summary", ""))[:320]
                time_str = pub_dt.astimezone(VN_TZ).strftime("%d/%m %H:%M") if pub_dt else ""

                seen_links.add(link)
                seen_titles.add(norm_title)
                items.append(
                    {
                        "source": source,
                        "title": title,
                        "summary": summary,
                        "link": link,
                        "time": time_str,
                    }
                )
                count += 1

        results[category] = items
        print(f"[INFO] {category}: thu thập được {len(items)} tin mới", flush=True)

    return results


def build_fallback_digest(news: Dict[str, List[Dict[str, str]]], date_str: str) -> str:
    lines = [f"<b>BẢN TIN TÀI CHÍNH &amp; BĐS - {date_str}</b>", "(Chế độ danh sách tin gốc)", ""]
    for category, items in news.items():
        lines.append(f"<b>{html.escape(category.upper())}</b>")
        picked = interleave_by_source(items, limit=8)
        if not picked:
            lines.append("• Chưa có tin mới trong 24 giờ qua.")
        for item in picked:
            t = html.escape(item["title"])
            src = html.escape(item["source"])
            link = html.escape(item["link"], quote=True)
            lines.append(f'• <a href="{link}">{t}</a> ({src})')
        lines.append("")
    lines.append(f"<i>— {html.escape(BRAND_SIGNATURE)}</i>")
    return "\n".join(lines).strip()


def build_fallback_fb_post(news: Dict[str, List[Dict[str, str]]], date_str: str) -> str:
    lines = [f"🔥 ĐIỂM NÓNG TÀI CHÍNH & BẤT ĐỘNG SẢN SÁNG {date_str}", ""]
    for category, items in news.items():
        lines.append(f"▶ {category.upper()}")
        picked = interleave_by_source(items, limit=4)
        for item in picked:
            lines.append(f"• {item['title']} ({item['source']})")
        lines.append("")
    lines.append("Bạn quan tâm tin nào nhất sáng nay? Bình luận cùng trao đổi nhé! 👇")
    lines.append("")
    lines.append(f"— {BRAND_SIGNATURE}")
    lines.append("#TaiChinh #BatDongSan #ChungKhoan #TinTucBuoiSang #tinhothalong")
    return "\n".join(lines).strip()


def build_fallback_card_data(news: Dict[str, List[Dict[str, str]]], date_str: str) -> Tuple[str, List[str]]:
    fin = interleave_by_source(news.get("Tài chính - Chứng khoán - Vĩ mô", []), limit=3)
    re_items = interleave_by_source(news.get("Bất động sản", []), limit=3)
    combined = []
    if fin:
        combined.append(fin[0]["title"])
    if re_items:
        combined.append(re_items[0]["title"])
    if len(fin) > 1:
        combined.append(fin[1]["title"])
    elif len(re_items) > 1:
        combined.append(re_items[1]["title"])
    while len(combined) < 3:
        combined.append("Cập nhật mới nhất thị trường tài chính & BĐS Việt Nam")

    headline = f"ĐIỂM NÓNG THỊ TRƯỜNG NGÀY {date_str}"
    if combined:
        headline = combined[0]
        if len(headline) > 78:
            headline = headline[:75].rstrip() + "..."
    return headline.upper(), combined[:3]


def _run_with_timeout(fn, timeout_sec: int):
    q: queue.Queue = queue.Queue(maxsize=1)

    def _worker():
        try:
            q.put((True, fn()))
        except Exception as exc:
            q.put((False, exc))

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    try:
        ok, val = q.get(timeout=timeout_sec)
    except queue.Empty:
        raise TimeoutError(f"Quá thời gian chờ {timeout_sec}s")
    if ok:
        return val
    raise val


def call_gemini(prompt: str, timeout_sec: int = 40) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Thiếu GEMINI_API_KEY")

    model = os.getenv("GEMINI_MODEL", "models/gemini-4-hydrogen").strip()
    fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip()
    client = genai.Client(api_key=api_key)

    def _run_interactions() -> str:
        interaction = client.interactions.create(
            model=model,
            input=prompt,
            generation_config={
                "max_output_tokens": 3072,
                "thinking_level": "low",
            },
        )
        text = (getattr(interaction, "output_text", None) or "").strip()
        if not text and getattr(interaction, "steps", None):
            last_step = interaction.steps[-1]
            text = (getattr(last_step, "text", None) or str(last_step)).strip()
        return text

    def _run_generate() -> str:
        response = client.models.generate_content(
            model=fallback_model,
            contents=prompt,
        )
        return (getattr(response, "text", None) or "").strip()

    try:
        text = _run_with_timeout(_run_interactions, timeout_sec)
        if text:
            return text
    except Exception as exc:
        print(f"[WARN] Interactions API lỗi/timeout ({exc}), thử fallback generate_content.", file=sys.stderr, flush=True)

    text = _run_with_timeout(_run_generate, timeout_sec)
    if not text:
        raise RuntimeError("Gemini trả về nội dung rỗng")
    return text


def build_corpus(news: Dict[str, List[Dict[str, str]]]) -> str:
    corpus_parts = []
    for category, items in news.items():
        corpus_parts.append(f"### {category}")
        for idx, item in enumerate(items, start=1):
            corpus_parts.append(
                f"{idx}. [{item['source']}] ({item['time']}) {item['title']}\n"
                f"   Tóm tắt: {item['summary']}\n"
                f"   Link: {item['link']}"
            )
    return "\n".join(corpus_parts)


def summarize_with_gemini(news: Dict[str, List[Dict[str, str]]], date_str: str) -> str:
    corpus = build_corpus(news)
    prompt = f"""Bạn là biên tập viên tài chính - bất động sản Việt Nam. Hãy tổng hợp bản tin buổi sáng ngày {date_str} từ danh sách tin RSS dưới đây.

Yêu cầu trình bày:
1. Dùng định dạng HTML tương thích Telegram: CHỈ dùng các thẻ <b>, <i>, <a href="URL">Nguồn</a>. KHÔNG dùng Markdown (** hay ##), KHÔNG dùng thẻ <br>, <p>, <ul>, <li>, <h1>.
2. Escape ký tự đặc biệt nếu cần (& thành &amp;).
3. Giữ nguyên URL chính xác từ dữ liệu nguồn, không tự bịa số liệu hay đường dẫn.
4. Lọc trùng và trộn đều tin từ nhiều báo khác nhau (CafeF, VnEconomy, Vietstock, Báo Đầu Tư, VnExpress).

Cấu trúc bản tin:
<b>BẢN TIN TÀI CHÍNH &amp; BĐS - {date_str}</b>

<b>1. Điểm nhấn nổi bật</b>
(3 ý ngắn gọn quan trọng nhất sáng nay)

<b>2. Tài chính - Chứng khoán - Vĩ mô</b>
(5-7 tin quan trọng: mỗi tin 1-2 câu súc tích + link nguồn dạng (<a href="URL">Tên báo</a>))

<b>3. Bất động sản</b>
(4-6 tin quan trọng: thị trường, pháp lý, dự án, lãi suất vay mua nhà + link nguồn dạng (<a href="URL">Tên báo</a>))

<b>4. Góc theo dõi hôm nay</b>
(1-2 câu ngắn về yếu tố/rủi ro/cơ hội đáng chú ý cho nhà đầu tư cá nhân)

<i>— {BRAND_SIGNATURE}</i>

Dữ liệu tin tức:
{corpus}
"""
    return call_gemini(prompt)

def build_facebook_sources(news: Dict[str, List[Dict[str, str]]]) -> str:
    """Tạo danh sách nguồn bài báo gốc kèm đường dẫn chính xác."""

    fin = interleave_by_source(
        news.get("Tài chính - Chứng khoán - Vĩ mô", []),
        limit=3
    )
    re_items = interleave_by_source(
        news.get("Bất động sản", []),
        limit=3
    )

    lines = ["", "📰 NGUỒN BÀI BÁO:" ]

    for item in fin + re_items:
        title = item["title"].strip()
        source = item["source"].strip()
        link = item["link"].strip()

        if not link:
            continue

        lines.append(f"• {title}")
        lines.append(f"  Nguồn: {source}")
        lines.append(f"  Đọc bài gốc: {link}")
        lines.append("")

    if len(lines) == 2:
        return ""

    return "\n".join(lines).strip()
def make_facebook_post_and_card(
    news: Dict[str, List[Dict[str, str]]], date_str: str, tg_digest: str
) -> Tuple[str, str, List[str]]:
    """Tạo bài đăng Fanpage thu hút (không HTML) + tiêu đề giật tít & 3 điểm nóng in lên ảnh bìa."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        fb_post = build_fallback_fb_post(news, date_str)
        headline, bullets = build_fallback_card_data(news, date_str)
        return fb_post, headline, bullets

    prompt = f"""Hãy tạo nội dung đăng Facebook Fanpage và tiêu đề in lên ảnh bìa cho bản tin sáng ngày {date_str}.
Trả về ĐÚNG theo định dạng sau (giữ nguyên các nhãn):

CARD_HEADLINE: <1 tiêu đề giật tít, ấn tượng, súc tích, IN HOA, tối đa 14 từ, phản ánh sự kiện nóng nhất sáng nay>
CARD_BULLET_1: <điểm nóng 1 ngắn gọn, tối đa 16 từ>
CARD_BULLET_2: <điểm nóng 2 ngắn gọn, tối đa 16 từ>
CARD_BULLET_3: <điểm nóng 3 ngắn gọn, tối đa 16 từ>
===FB_POST===
<bài đăng Facebook hoàn chỉnh>

Yêu cầu cho phần FB_POST:
- CHỈ dùng văn bản thuần (KHÔNG dùng thẻ HTML như <b>, <a>, KHÔNG dùng Markdown như ** hay ##).
- Không tự tạo hoặc bịa đường dẫn bài báo.
- Phần nguồn bài báo gốc sẽ được chương trình tự động bổ sung sau khi Gemini tạo nội dung.
- Nội dung chính cần tập trung vào tin tức, nhận định và câu hỏi tương tác.
- Tiêu đề bắt mắt ở dòng đầu, dùng emoji vừa phải, bố cục thoáng dễ đọc trên điện thoại.
- Gồm: 3 điểm nóng Tài chính - Ngân hàng - Chứng khoán; 3 điểm nóng Bất động sản; 1 câu nhận định ngắn; 1 câu hỏi gợi mở bình luận.
- Cuối bài bắt buộc có dòng chữ ký: — {BRAND_SIGNATURE}
- Kèm 4-5 hashtag tiếng Việt phù hợp (có #tinhothalong).

Nội dung gốc:
{clean_html(tg_digest)}
"""
    try:
        raw = call_gemini(prompt)
        card_headline = ""
        bullets: List[str] = []
        fb_post = raw

        if "===FB_POST===" in raw:
            meta_part, fb_part = raw.split("===FB_POST===", 1)
            fb_post = fb_part.strip()
            for line in meta_part.splitlines():
                s = line.strip()
                if s.startswith("CARD_HEADLINE:"):
                    card_headline = s.split(":", 1)[1].strip()
                elif re.match(r"^CARD_BULLET_[123]:", s):
                    b = s.split(":", 1)[1].strip()
                    if b:
                        bullets.append(b)
        fb_post = re.sub(r"<[^>]+>", "", fb_post)
        fb_post = html.unescape(fb_post).replace("**", "").strip()

        if BRAND_SIGNATURE.lower() not in fb_post.lower():
            fb_post = f"{fb_post}\n\n— {BRAND_SIGNATURE}"

        source_section = build_facebook_sources(news)
        if source_section:
            fb_post = f"{fb_post}\n\n{source_section}"

        fb_h, fb_b = build_fallback_card_data(news, date_str)
        if not card_headline:
            card_headline = fb_h
        if len(bullets) < 3:
            bullets = (bullets + fb_b)[:3]

        return fb_post, card_headline.upper(), bullets[:3]
    except Exception as exc:
        print(f"[WARN] Lỗi tạo bài Facebook/ảnh bằng Gemini ({exc}), dùng bản dự phòng.", file=sys.stderr, flush=True)
        fb_post = build_fallback_fb_post(news, date_str)
        headline, bullets = build_fallback_card_data(news, date_str)
        return fb_post, headline, bullets


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    bold_candidates = [
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDisplay-Bold.ttf",
        "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ]
    regular_candidates = [
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDisplay-Regular.ttf",
        "/usr/share/fonts/truetype/roboto/unhinted/RobotoTTF/Roboto-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for path in bold_candidates if bold else regular_candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int, max_lines: int) -> List[str]:
    words = text.split()
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            if len(lines) == max_lines - 1:
                break
    if current and len(lines) < max_lines:
        lines.append(current)

    # Nếu còn chữ chưa đưa hết vào, cắt gọn dòng cuối bằng "..."
    consumed_words = len(" ".join(lines).split())
    if consumed_words < len(words) and lines:
        last = lines[-1]
        while last:
            candidate = last + "..."
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if bbox[2] - bbox[0] <= max_width:
                lines[-1] = candidate
                break
            last = last[:-1].rstrip()
    return lines


def render_news_card(date_str: str, headline: str, bullets: List[str], signature: str = BRAND_SIGNATURE) -> bytes:
    """Tạo ảnh bìa 1080x1080 chuyên nghiệp tông xanh navy - vàng gold, chữ tiếng Việt sắc nét."""
    W, H = 1080, 1080
    img = Image.new("RGB", (W, H), (10, 24, 44))
    draw = ImageDraw.Draw(img, "RGBA")

    # Nền gradient dọc xanh đậm sang trọng
    for y in range(H):
        t = y / H
        r = int(9 + (18 - 9) * t)
        g = int(22 + (45 - 22) * t)
        b = int(42 + (78 - 42) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    # Họa tiết đường nét hiện đại ở góc phải
    draw.ellipse((740, -140, 1260, 380), fill=(218, 178, 76, 22))
    draw.ellipse((-180, 760, 360, 1280), fill=(56, 130, 210, 28))
    draw.line([(0, 180), (1080, 40)], fill=(255, 255, 255, 16), width=2)
    draw.line([(0, 960), (1080, 820)], fill=(218, 178, 76, 22), width=2)

    # Khung viền vàng mảnh
    draw.rounded_rectangle((34, 34, W - 34, H - 34), radius=24, outline=(218, 178, 76, 110), width=2)

    gold = (242, 201, 76, 255)
    white = (255, 255, 255, 255)
    light_gray = (210, 222, 238, 255)

    font_badge = _load_font(26, bold=True)
    font_date = _load_font(28, bold=True)
    font_headline = _load_font(56, bold=True)
    font_sub = _load_font(24, bold=True)
    font_num = _load_font(30, bold=True)
    font_bullet = _load_font(30, bold=False)
    font_footer = _load_font(24, bold=False)
    font_sig = _load_font(30, bold=True)

    # Thanh trên: Nhãn chuyên mục (tự co giãn theo chữ) + Ngày tháng
    badge_text = "BẢN TIN TÀI CHÍNH & BĐS"
    bb = draw.textbbox((0, 0), badge_text, font=font_badge)
    badge_w = bb[2] - bb[0]
    draw.rounded_rectangle((74, 78, 74 + badge_w + 52, 134), radius=28, fill=gold)
    draw.text((100, 91), badge_text, font=font_badge, fill=(10, 24, 44, 255))

    date_text = f"SÁNG {date_str}"
    db = draw.textbbox((0, 0), date_text, font=font_date)
    draw.text((W - 74 - (db[2] - db[0]), 91), date_text, font=font_date, fill=gold)

    # Tiêu đề giật tít nổi bật
    headline_lines = _wrap_text(draw, headline.strip(), font_headline, max_width=W - 148, max_lines=3)
    y = 178
    for line in headline_lines:
        draw.text((74, y), line, font=font_headline, fill=white)
        y += 72

    # Đường nhấn màu vàng dưới tiêu đề
    bar_y = max(y + 14, 345)
    draw.rounded_rectangle((74, bar_y, 260, bar_y + 8), radius=4, fill=gold)
    draw.text((74, bar_y + 26), "3 ĐIỂM NÓNG ĐÁNG CHÚ Ý NHẤT HÔM NAY", font=font_sub, fill=gold)

    # 3 khung tin nổi bật
    card_top = bar_y + 78
    card_gap = 22
    card_h = 132
    max_text_w = W - 148 - 118

    for idx, text in enumerate(bullets[:3], start=1):
        y1 = card_top + (idx - 1) * (card_h + card_gap)
        y2 = y1 + card_h
        if y2 > H - 135:
            break

        draw.rounded_rectangle((74, y1, W - 74, y2), radius=16, fill=(18, 40, 68, 225), outline=(255, 255, 255, 30), width=1)
        draw.rounded_rectangle((74, y1, 84, y2), radius=4, fill=gold)

        # Số thứ tự 01, 02, 03
        num_text = f"0{idx}"
        draw.rounded_rectangle((108, y1 + 38, 174, y1 + 94), radius=12, fill=(242, 201, 76, 38), outline=gold, width=2)
        nb = draw.textbbox((0, 0), num_text, font=font_num)
        draw.text((141 - (nb[2] - nb[0]) // 2, y1 + 48), num_text, font=font_num, fill=gold)

        b_lines = _wrap_text(draw, text.strip(), font_bullet, max_width=max_text_w, max_lines=2)
        line_h = 40
        start_by = y1 + (card_h - len(b_lines) * line_h) // 2 - 2
        for li, b_line in enumerate(b_lines):
            draw.text((196, start_by + li * line_h), b_line, font=font_bullet, fill=light_gray)

    # Chân ảnh: Nguồn tổng hợp + chữ ký "tinhothalong"
    draw.line([(74, H - 114), (W - 74, H - 114)], fill=(218, 178, 76, 120), width=2)
    draw.text((74, H - 90), "Tổng hợp từ CafeF • VnEconomy • Vietstock • Báo Đầu Tư", font=font_footer, fill=(170, 190, 215, 255))

    sig_text = f"— {signature}"
    sb = draw.textbbox((0, 0), sig_text, font=font_sig)
    draw.text((W - 74 - (sb[2] - sb[0]), H - 94), sig_text, font=font_sig, fill=gold)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def split_message(text: str, limit: int = TELEGRAM_CHUNK_LIMIT) -> List[str]:
    if len(text) <= limit:
        return [text]

    chunks: List[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(line) <= limit:
                current = line
            else:
                for i in range(0, len(line), limit):
                    chunks.append(line[i : i + limit])
                current = ""
    if current:
        chunks.append(current)
    return chunks


def send_telegram(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID")

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    for chunk in split_message(message):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        resp = requests.post(api_url, json=payload, timeout=20)
        if resp.status_code == 400:
            print(f"[WARN] Telegram từ chối HTML ({resp.text}), thử gửi dạng văn bản thuần.", file=sys.stderr, flush=True)
            plain_payload = {
                "chat_id": chat_id,
                "text": clean_html(chunk),
                "disable_web_page_preview": True,
            }
            resp = requests.post(api_url, json=plain_payload, timeout=20)
        resp.raise_for_status()


def send_telegram_photo(image_bytes: bytes, caption: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    api_url = f"https://api.telegram.org/bot{token}/sendPhoto"
    resp = requests.post(
        api_url,
        data={"chat_id": chat_id, "caption": caption[:1000]},
        files={"photo": ("briefing.png", image_bytes, "image/png")},
        timeout=25,
    )
    resp.raise_for_status()


def post_to_facebook(fb_post: str, image_bytes: bytes | None = None) -> None:
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    page_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not page_token:
        print("[INFO] Chưa cấu hình FB_PAGE_ID hoặc FB_PAGE_ACCESS_TOKEN, bỏ qua đăng Fanpage.", flush=True)
        return

    graph_version = os.getenv("FB_GRAPH_VERSION", "v27.0").strip()

    # Ưu tiên đăng kèm ảnh bìa qua /photos (dùng tham số caption)
    if image_bytes:
        photo_url = f"https://graph.facebook.com/{graph_version}/{page_id}/photos"
        resp = requests.post(
            photo_url,
            data={
                "caption": fb_post,
                "access_token": page_token,
            },
            files={"source": ("briefing.png", image_bytes, "image/png")},
            timeout=30,
        )
        if resp.ok:
            data = resp.json()
            post_id = data.get("post_id") or data.get("id", "")
            print(f"[INFO] Đã đăng bài kèm ảnh lên Fanpage Facebook thành công (post_id={post_id}).", flush=True)
            return
        print(f"[WARN] Đăng ảnh lên Facebook lỗi ({resp.status_code}: {resp.text}), thử đăng bài chữ.", file=sys.stderr, flush=True)

    # Dự phòng đăng chữ thuần qua /feed (dùng tham số message)
    api_url = f"https://graph.facebook.com/{graph_version}/{page_id}/feed"
    resp = requests.post(
        api_url,
        data={
            "message": fb_post,
            "access_token": page_token,
        },
        timeout=25,
    )
    if not resp.ok:
        raise RuntimeError(f"Facebook API lỗi ({resp.status_code}): {resp.text}")

    post_id = resp.json().get("id", "")
    print(f"[INFO] Đã đăng bài chữ lên Fanpage Facebook thành công (post_id={post_id}).", flush=True)


def main() -> None:
    now_vn = datetime.now(VN_TZ)
    date_str = now_vn.strftime("%d/%m/%Y")

    news = fetch_news()
    total_items = sum(len(items) for items in news.values())
    if total_items == 0:
        raise RuntimeError("Không thu thập được tin nào từ tất cả các nguồn RSS.")

    gemini_ok = False
    try:
        print("[INFO] Đang gọi Gemini tóm tắt bản tin Telegram...", flush=True)
        digest = summarize_with_gemini(news, date_str)
        gemini_ok = True
    except Exception as exc:
        print(f"[WARN] Lỗi khi tóm tắt bằng Gemini ({exc}), chuyển sang danh sách tin gốc.", file=sys.stderr, flush=True)
        digest = build_fallback_digest(news, date_str)

    if gemini_ok:
        print("[INFO] Đang tạo bài đăng Facebook & tiêu đề ảnh bìa...", flush=True)
        fb_post, card_headline, card_bullets = make_facebook_post_and_card(news, date_str, digest)
    else:
        fb_post = build_fallback_fb_post(news, date_str)
        card_headline, card_bullets = build_fallback_card_data(news, date_str)

    image_bytes: bytes | None = None
    try:
        print("[INFO] Đang vẽ ảnh bìa 1080x1080...", flush=True)
        image_bytes = render_news_card(date_str, card_headline, card_bullets, signature=BRAND_SIGNATURE)
    except Exception as exc:
        print(f"[WARN] Lỗi vẽ ảnh bìa ({exc}), sẽ đăng bài chữ thuần.", file=sys.stderr, flush=True)

    if os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes"):
        if image_bytes:
            with open("preview_card.png", "wb") as f:
                f.write(image_bytes)
            print("[INFO] Đã lưu ảnh xem trước: preview_card.png", flush=True)
        print("\n=== BẢN TIN TELEGRAM ===\n")
        print(digest)
        print("\n=== TIÊU ĐỀ ẢNH ===\n", card_headline, "\n", card_bullets)
        print("\n=== BÀI ĐĂNG FACEBOOK ===\n")
        print(fb_post)
        return

    if image_bytes:
        try:
            send_telegram_photo(image_bytes, f"Ảnh bìa Fanpage sáng {date_str} — {BRAND_SIGNATURE}")
        except Exception as exc:
            print(f"[WARN] Gửi ảnh xem trước lên Telegram lỗi ({exc}).", file=sys.stderr, flush=True)

    send_telegram(digest)
    print(f"[INFO] Đã gửi bản tin ngày {date_str} lên Telegram thành công.", flush=True)

    try:
        post_to_facebook(fb_post, image_bytes=image_bytes)
    except Exception as exc:
        print(f"[WARN] Đăng Fanpage Facebook lỗi ({exc}).", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
