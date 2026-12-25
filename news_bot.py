import html
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List

import feedparser
import requests
from google import genai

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
                print(f"[WARN] Không lấy được RSS {source} ({url}): {exc}", file=sys.stderr)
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
        print(f"[INFO] {category}: thu thập được {len(items)} tin mới")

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
    return "\n".join(lines).strip()


def build_fallback_fb_post(news: Dict[str, List[Dict[str, str]]], date_str: str) -> str:
    lines = [f"BẢN TIN TÀI CHÍNH & BẤT ĐỘNG SẢN SÁNG {date_str}", ""]
    for category, items in news.items():
        lines.append(f"▶ {category.upper()}")
        picked = interleave_by_source(items, limit=4)
        for item in picked:
            lines.append(f"• {item['title']} ({item['source']})")
        lines.append("")
    lines.append("Bạn quan tâm tin nào nhất sáng nay? Bình luận cùng thảo luận nhé!")
    lines.append("#TaiChinh #BatDongSan #ChungKhoan #TinTucBuoiSang")
    return "\n".join(lines).strip()


def call_gemini(prompt: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Thiếu GEMINI_API_KEY")

    model = os.getenv("GEMINI_MODEL", "models/gemini-4-hydrogen").strip()
    client = genai.Client(api_key=api_key)

    # Ưu tiên Interactions API (chuẩn mới nhất từ Google AI Studio)
    try:
        interaction = client.interactions.create(
            model=model,
            input=prompt,
            generation_config={
                "max_output_tokens": 8192,
                "thinking_level": "medium",
            },
        )
        text = (getattr(interaction, "output_text", None) or "").strip()
        if not text and getattr(interaction, "steps", None):
            last_step = interaction.steps[-1]
            text = (getattr(last_step, "text", None) or str(last_step)).strip()
        if text:
            return text
    except Exception as exc:
        print(f"[WARN] Interactions API lỗi ({exc}), thử fallback generate_content.", file=sys.stderr)

    # Dự phòng dùng generate_content nếu bản SDK/model không hỗ trợ Interactions API
    fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip()
    response = client.models.generate_content(
        model=fallback_model,
        contents=prompt,
    )
    text = (getattr(response, "text", None) or "").strip()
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

Dữ liệu tin tức:
{corpus}
"""
    return call_gemini(prompt)


def make_facebook_post(news: Dict[str, List[Dict[str, str]]], date_str: str, tg_digest: str) -> str:
    """Chuyển bản tin thành bài đăng Facebook Fanpage thuần văn bản, thu hút, không chứa thẻ HTML."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return build_fallback_fb_post(news, date_str)

    prompt = f"""Hãy viết lại bản tin dưới đây thành MỘT bài đăng Facebook Fanpage chuyên nghiệp, ngắn gọn, dễ đọc trên điện thoại cho ngày {date_str}.

Yêu cầu bắt buộc:
- CHỈ dùng văn bản thuần (KHÔNG dùng thẻ HTML như <b>, <a>, KHÔNG dùng Markdown như ** hay ##).
- Không dán nhiều link dài vào bài (Facebook bóp tương tác nếu chứa nhiều link ngoài). Chỉ cần ghi ngắn tên nguồn trong ngoặc, ví dụ: (Nguồn: VnEconomy).
- Dùng emoji vừa phải, bố cục thoáng, dễ lướt.
- Kết thúc bằng 1 câu hỏi gợi mở bình luận ngắn gọn và 4-5 hashtag tiếng Việt phù hợp.
- Độ dài vừa phải (khoảng 250-400 chữ).

Cấu trúc:
1. Tiêu đề bắt mắt (IN HOA) cho bản tin sáng {date_str}
2. 3 điểm nóng Tài chính - Ngân hàng - Chứng khoán
3. 3 điểm nóng Bất động sản
4. 1 câu nhận định ngắn cho người đọc / nhà đầu tư
5. Câu hỏi tương tác + hashtag

Nội dung gốc:
{clean_html(tg_digest)}
"""
    try:
        fb_text = call_gemini(prompt)
        fb_text = re.sub(r"<[^>]+>", "", fb_text)
        fb_text = html.unescape(fb_text)
        fb_text = fb_text.replace("**", "").strip()
        return fb_text
    except Exception as exc:
        print(f"[WARN] Lỗi tạo bài Facebook bằng Gemini ({exc}), dùng bản tin rút gọn.", file=sys.stderr)
        return build_fallback_fb_post(news, date_str)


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
            print(f"[WARN] Telegram từ chối HTML ({resp.text}), thử gửi dạng văn bản thuần.", file=sys.stderr)
            plain_payload = {
                "chat_id": chat_id,
                "text": clean_html(chunk),
                "disable_web_page_preview": True,
            }
            resp = requests.post(api_url, json=plain_payload, timeout=20)
        resp.raise_for_status()


def post_to_facebook(fb_post: str) -> None:
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    page_token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not page_token:
        print("[INFO] Chưa cấu hình FB_PAGE_ID hoặc FB_PAGE_ACCESS_TOKEN, bỏ qua đăng Fanpage.")
        return

    graph_version = os.getenv("FB_GRAPH_VERSION", "v27.0").strip()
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
    print(f"[INFO] Đã đăng bài lên Fanpage Facebook thành công (post_id={post_id}).")


def main() -> None:
    now_vn = datetime.now(VN_TZ)
    date_str = now_vn.strftime("%d/%m/%Y")

    news = fetch_news()
    total_items = sum(len(items) for items in news.values())
    if total_items == 0:
        raise RuntimeError("Không thu thập được tin nào từ tất cả các nguồn RSS.")

    try:
        digest = summarize_with_gemini(news, date_str)
    except Exception as exc:
        print(f"[WARN] Lỗi khi tóm tắt bằng Gemini ({exc}), chuyển sang danh sách tin gốc.", file=sys.stderr)
        digest = build_fallback_digest(news, date_str)

    fb_post = make_facebook_post(news, date_str, digest)

    if os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes"):
        print("\n=== BẢN TIN TELEGRAM ===\n")
        print(digest)
        print("\n=== BÀI ĐĂNG FACEBOOK ===\n")
        print(fb_post)
        return

    send_telegram(digest)
    print(f"[INFO] Đã gửi bản tin ngày {date_str} lên Telegram thành công.")

    try:
        post_to_facebook(fb_post)
    except Exception as exc:
        print(f"[WARN] Đăng Fanpage Facebook lỗi ({exc}).", file=sys.stderr)


if __name__ == "__main__":
    main()
