#!/usr/bin/env python3
"""
ESS 업계 주간 뉴스 브리핑 에이전트
삼성SDI ESS시스템개발 엔지니어를 위한 경쟁사 동향 및 업계 뉴스 자동 수집/발송
매주 월요일 아침 회사 이메일로 발송
"""

import feedparser
import anthropic
import smtplib
import json
import re
import sys
import time
import urllib.parse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path


# ─────────────────────────────────────────────────────────────
# 설정 로드
# ─────────────────────────────────────────────────────────────

def load_config():
    config_path = Path(__file__).parent / "config.json"
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


# ─────────────────────────────────────────────────────────────
# 검색 키워드 정의
# ─────────────────────────────────────────────────────────────

SEARCH_QUERIES = {
    "경쟁사 동향": [
        "CATL ESS battery new product",
        "BYD energy storage system launch",
        "LG에너지솔루션 ESS 신제품",
        "Panasonic energy storage battery",
        "Tesla Megapack energy storage news",
        "Fluence energy storage",
        "ENVISION AESC ESS battery",
        "Sungrow energy storage system",
        "Hithium battery ESS",
    ],
    "업계 시장 동향": [
        "ESS 에너지저장장치 시장 동향",
        "grid scale energy storage market",
        "배터리 ESS 수주 계약",
        "energy storage system tender contract",
    ],
    "기술 트렌드": [
        "리튬인산철 LFP ESS 기술",
        "solid state battery ESS",
        "energy storage system fire safety",
        "배터리 ESS 효율 기술 개발",
    ],
    "정책 규제": [
        "ESS 에너지저장장치 정책 규제",
        "energy storage regulation policy",
        "재생에너지 ESS 연계 정책",
    ],
    "미국 시장 동향": [
        "USA energy storage system market",
        "US grid battery storage deployment",
        "America ESS utility scale project",
        "IRA inflation reduction act battery storage",
        "US energy storage capacity installation",
    ],
    "UL/NFPA 인증 규격": [
        "UL 9540 energy storage system certification",
        "NFPA 855 energy storage standard update",
        "UL 1973 battery system standard",
        "ESS fire safety certification standard",
        "energy storage system safety standard",
        "LSFT large scale fire test battery ESS",
        "large scale fire testing energy storage",
    ],
}

# 중국 경쟁사 동향 — 중국어 쿼리로 별도 수집 (Google News 중국어판)
CHINA_SEARCH_QUERIES = {
    "중국 경쟁사 동향": [
        "宁德时代 储能 新产品",
        "比亚迪 储能系统",
        "阳光电源 储能",
        "海辰储能 电池",
        "亿纬锂能 储能",
        "中国 储能 出海 项目",
        "中国 储能 市场 动态",
    ],
}

# 전기신문 전용 RSS는 존재하지 않아 site: 검색으로 대체 (Google News 한국어판)
DOMESTIC_MEDIA_QUERIES = {
    "전기신문 (국내 배터리·ESS)": [
        "배터리 ESS site:electimes.com",
        "에너지저장장치 site:electimes.com",
    ],
}

# 검색 없이 피드 자체를 그대로 수집하는 해외 전문 매체 (검증된 RSS 주소)
FIXED_FEEDS = {
    "해외 전문매체 동향": [
        ("Energy-Storage.News", "https://www.energy-storage.news/feed/"),
        ("PV Magazine", "https://www.pv-magazine.com/tag/energy-storage/feed/"),
    ],
}


# ─────────────────────────────────────────────────────────────
# 뉴스 수집 (Google News RSS - 무료, API 키 불필요)
# ─────────────────────────────────────────────────────────────

GOOGLE_NEWS_LOCALES = {
    "ko": "hl=ko&gl=KR&ceid=KR:ko",
    "en": "hl=en-US&gl=US&ceid=US:en",
    "zh": "hl=zh-CN&gl=CN&ceid=CN:zh",
}


MAX_RETRIES = 2            # 실패한 피드 하나를 다시 시도하는 횟수
RETRY_WAIT_SECONDS = 10
MIN_PER_CATEGORY = 15      # 카테고리별로 모델에 전달하는 최소 한도
MIN_PER_SOURCE = 3         # 검색어나 피드가 많은 카테고리는 하나당 이만큼 한도를 늘린다


class FeedError(Exception):
    """피드를 정상적으로 받지 못함 (기사가 0건인 것과 구분)"""


def parse_feed(url: str, retries: int = MAX_RETRIES):
    """RSS를 읽는다. feedparser는 접속 오류나 차단에도 예외를 내지 않으므로 직접 확인한다."""
    for attempt in range(retries + 1):
        feed = feedparser.parse(url)
        status = feed.get("status", 0)
        if status < 400 and feed.get("version"):
            return feed
        if attempt < retries:
            time.sleep(RETRY_WAIT_SECONDS * (attempt + 1))
    raise FeedError(f"HTTP {status}" if status else str(feed.get("bozo_exception", "응답 없음")))


def recent_articles(feed, days: int, limit: int, source_name: str = "") -> list[dict]:
    """피드에서 최근 N일 기사를 앞에서부터 limit건까지 고른다."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    articles = []
    for entry in feed.entries:
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        if not parsed or not entry.get("title") or not entry.get("link"):
            continue
        pub_date = datetime(*parsed[:6], tzinfo=timezone.utc)
        if pub_date < cutoff:
            continue
        articles.append({
            "title": entry.title,
            "link": entry.link,
            "summary": entry.get("summary", "")[:400],
            "published": pub_date.strftime("%Y-%m-%d"),
            "source": source_name or entry.get("source", {}).get("title", ""),
        })
        if len(articles) == limit:
            break
    return articles


def query_locale(query: str) -> str:
    """한글이 있으면 한국어판, 없으면 영어판에서 검색한다."""
    return "ko" if re.search("[가-힣]", query) else "en"


def fetch_google_news(query: str, days: int = 7, locale: str = "ko", retries: int = MAX_RETRIES) -> list[dict]:
    """Google News RSS에서 최근 N일 뉴스 수집 (locale: ko=한국어, en=영어, zh=중국어)"""
    # when:Nd가 없으면 오래된 기사가 앞자리를 차지해 최근 기사를 놓친다
    encoded_query = urllib.parse.quote(f"{query} when:{days}d")
    url = f"https://news.google.com/rss/search?q={encoded_query}&{GOOGLE_NEWS_LOCALES[locale]}"
    return recent_articles(parse_feed(url, retries), days, limit=10)


def fetch_fixed_feed(source_name: str, url: str, days: int = 7, retries: int = MAX_RETRIES) -> list[dict]:
    """검색 쿼리 없이 전문 매체 RSS 피드를 그대로 수집 (최근 N일)"""
    return recent_articles(parse_feed(url, retries), days, limit=15, source_name=source_name)


def merge_articles(article_lists: list[list[dict]], seen_titles: set) -> list[dict]:
    """검색어별 결과를 한 건씩 번갈아 담아, 앞 검색어가 한도를 다 쓰지 않게 한다."""
    limit = max(MIN_PER_CATEGORY, MIN_PER_SOURCE * len(article_lists))
    merged = []
    for row in zip_longest(*article_lists):
        for article in row:
            if article is None or len(merged) == limit:
                continue
            title_key = article["title"][:60].lower()
            if title_key not in seen_titles:
                seen_titles.add(title_key)
                merged.append(article)
    return merged


def collect_all_news() -> tuple[dict[str, list[dict]], list[str], int]:
    """카테고리별 뉴스 수집, 중복 제거. (기사, 실패한 출처, 전체 출처 수)를 돌려준다."""
    jobs = {}
    for category, queries in SEARCH_QUERIES.items():
        jobs[category] = [(q, fetch_google_news, {"query": q, "locale": query_locale(q)}) for q in queries]
    for category, queries in DOMESTIC_MEDIA_QUERIES.items():
        jobs[category] = [(q, fetch_google_news, {"query": q, "locale": "ko"}) for q in queries]
    for category, queries in CHINA_SEARCH_QUERIES.items():
        jobs[category] = [(q, fetch_google_news, {"query": q, "locale": "zh"}) for q in queries]
    for category, feeds in FIXED_FEEDS.items():
        jobs[category] = [(name, fetch_fixed_feed, {"source_name": name, "url": url}) for name, url in feeds]

    result = {}
    failed = []
    seen_titles = set()
    for category, sources in jobs.items():
        article_lists = []
        for name, fetch, kwargs in sources:
            # 여러 곳이 이미 실패했으면 차단된 것으로 보고 재시도로 시간을 쓰지 않는다
            retries = MAX_RETRIES if len(failed) < 3 else 0
            try:
                article_lists.append(fetch(**kwargs, retries=retries))
            except Exception as e:
                failed.append(name)
                print(f"  ⚠️  수집 실패 [{name[:30]}]: {e}")
            time.sleep(0.8)

        result[category] = merge_articles(article_lists, seen_titles)
        counts = ", ".join(str(len(a)) for a in article_lists)
        print(f"  ✅ {category}: {len(result[category])}건 (검색어별 {counts})")

    source_count = sum(len(sources) for sources in jobs.values())
    total = sum(len(v) for v in result.values())
    print(f"  📊 총 수집: {total}건, 실패한 출처: {len(failed)}/{source_count}")
    return result, failed, source_count


# ─────────────────────────────────────────────────────────────
# AI 분석 및 브리핑 생성
# ─────────────────────────────────────────────────────────────

def build_article_text(news_by_category: dict) -> str:
    lines = []
    for category, articles in news_by_category.items():
        if not articles:
            continue
        lines.append(f"\n## [{category}]")
        for i, a in enumerate(articles, 1):
            lines.append(
                f"{i}. [{a['published']}] {a['source']}\n"
                f"   제목: {a['title']}\n"
                f"   내용: {a['summary']}\n"
                f"   링크: {a['link']}"
            )
    return "\n".join(lines)


def generate_briefing(news_by_category: dict, config: dict) -> str:
    """Claude API로 브리핑 HTML 생성"""
    client = anthropic.Anthropic(api_key=config["anthropic_api_key"])

    articles_text = build_article_text(news_by_category)
    week_start = (datetime.now() - timedelta(days=7)).strftime("%m/%d")
    week_end = datetime.now().strftime("%m/%d")

    prompt = f"""당신은 삼성SDI ESS시스템개발팀을 위한 업계 인텔리전스 분석가입니다.

아래 지난 1주일({week_start}~{week_end}) 동안 수집된 뉴스를 분석하여 주간 브리핑 리포트를 작성해 주세요.

수신자 프로필:
- 삼성SDI ESS시스템개발 엔지니어
- 주요 관심사: 경쟁사(CATL, BYD, LG에너지솔루션, 파나소닉, Tesla Energy, Sungrow, Hithium, EVE Energy 등 중국 업체 포함) 동향, ESS 기술 트렌드, 시장 변화. 특히 중국 ESS 업체들의 신제품·수주·해외 진출 동향에 각별히 주목할 것
- 목적: 업무에 바로 활용 가능한 경쟁 인텔리전스

=== 수집된 뉴스 (RSS 기반, 출처 명시됨) ===
{articles_text}

=== 추가 리서치 지침 (web_search 툴 사용) ===
위 RSS 수집 결과만으로 부족하면 web_search 툴로 보완하세요. 특히:
- "SNE리서치 ESS 시장", "SNE Research energy storage market" 등의 키워드로 SNE리서치 관련 최신 보고서·통계·뉴스를 검색해서 반영
- 중국 경쟁사 동향이 부족하면 "CATL储能", "比亚迪储能" 등 중국어 키워드로 추가 검색해서 보완
- UL/NFPA 인증 규격 기사가 없다면 관련 키워드로 한 번 검색하고, 그래도 새 소식이 없으면 섹션을 생략
- web_search로 찾은 내용은 반드시 실제 매체명/기관명을 출처로 명시하세요 (예: "SNE리서치에 따르면...", "Reuters 보도에 따르면...")
- 검색은 꼭 필요한 경우에만 사용하고, 무분별하게 여러 번 반복하지 마세요

=== 작성 요령 ===
바쁜 엔지니어가 3분 안에 읽는 브리핑입니다. 수집된 기사를 모두 다루지 말고 핵심만 고르세요.

1. 묶기: 같은 사건을 다룬 기사는 매체, 언어, 카테고리가 달라도 하나의 항목으로 합칩니다. 한 사건은 본문 전체에서 한 번만 씁니다. 매체마다 수치가 다르면 두 값과 출처를 함께 적습니다.
2. 고르기: 아래에 해당하는 소식만 중요한 순서로 본문에 최대 12개 씁니다. 중요한 소식이 적으면 더 적게 씁니다.
   - 경쟁사의 신제품, 대형 수주, 증설, 해외 진출
   - 화재·안전 사고, UL/NFPA 등 규격 변경
   - 수주나 설계에 영향을 주는 정책, 관세, 시장 변화
3. 빼기: 주가와 투자 의견, 단순 홍보, 행사 안내, 새 사실이 없는 전망이나 해설, ESS와 관련이 약한 기사
   - 처음 발표된 지 2주가 넘은 소식을 다시 다룬 기사도 제외합니다. 새로 확정되거나 바뀐 내용이 있을 때만 그 부분을 씁니다.
   - 대형 수주와 인증 소식은 web_search로 처음 발표된 날짜를 확인합니다.
4. 줄이기: 항목마다 1~2문장으로, 무엇이 달라졌는지와 핵심 수치(MW, MWh, 금액, 일정)만 씁니다. 배경 설명은 생략합니다.
5. 전체 분량은 공백을 포함해 3,000자 이내로 합니다 (링크 주소 제외).
6. 각 항목 끝에 대표 출처를 링크로 1개, 꼭 필요할 때만 2개 답니다. 위 자료에 있거나 web_search로 확인한 링크만 사용합니다.
7. 쓸 소식이 없는 섹션은 제목까지 통째로 생략합니다.

반드시 아래 HTML 구조로 작성해 주세요. CSS 스타일은 포함하지 말고 태그만 사용:

<h2>📋 이번 주 핵심 요약</h2>
<ul>
  <li>가장 중요한 3가지만, 각각 한 문장</li>
</ul>

<h2>🏭 경쟁사 동향</h2>  (중국 업체 포함, 최대 5개)
<ul>
  <li><b>업체명</b>: 내용 (<a href="링크">출처, 날짜</a>)</li>
</ul>

<h2>📈 시장 / 정책</h2>  (한국, 미국, 중국 등, 최대 4개)
<ul>
  <li><b>주제</b>: 내용 (<a href="링크">출처, 날짜</a>)</li>
</ul>

<h2>🔬 기술 / 안전 / 인증 규격</h2>  (UL 9540, UL 1973, NFPA 855, LSFT 포함, 최대 3개)
<ul>
  <li><b>주제</b>: 내용 (<a href="링크">출처, 날짜</a>)</li>
</ul>

<h2>💡 삼성SDI 시사점</h2>  (최대 3개, 각 한 문장. 본문에 쓴 사실에만 근거)
<ul>
  <li>...</li>
</ul>

괄호 안의 개수 제한과 설명은 지침이므로 출력하지 마세요.

중요: 최종 응답에는 "검색하겠습니다", "리포트를 작성하겠습니다" 같은 진행 상황 설명이나 안내 문구를 절대 포함하지 마세요. 마크다운 코드펜스(```)도 사용하지 마세요. <!DOCTYPE html>, <html>, <head>, <body> 같은 페이지 전체 래퍼 태그도 포함하지 마세요 — 이 콘텐츠는 이미 완성된 이메일 안에 삽입됩니다. 오직 위 구조의 <h2>로 시작하는 본문 HTML 태그만 출력하세요.
"""

    message = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=10000,
        tools=[{
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": 5,
        }],
        messages=[{"role": "user", "content": prompt}],
    )

    if message.stop_reason == "max_tokens":
        print("  ⚠️  응답이 max_tokens 한도에 도달해 잘렸을 수 있습니다.")

    # web_search로 여러 번 검색하면 실제 리포트 본문이 텍스트 블록 여러 개로
    # 쪼개져 나올 수 있고, 문장 중간에 태그가 하나도 없는 블록도 생길 수 있다.
    # 태그 유무로 블록을 골라내면 내용이 통째로 사라지므로, 모든 텍스트
    # 블록을 순서대로 그대로 이어붙인다 (HTML은 여분의 줄바꿈을 무시하므로
    # 이어붙이는 지점이 문장 중간이어도 렌더링에는 영향이 없다).
    def _strip_code_fence(text: str) -> str:
        text = text.strip()
        if text.startswith("```"):
            lines = text.split("\n")[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        return text

    text_blocks = [
        _strip_code_fence(block.text)
        for block in message.content
        if block.type == "text"
    ]
    briefing_html = "\n\n".join(text_blocks).strip()

    # 모델이 안내 문구나 <!DOCTYPE html>/<html>/<head>/<body> 페이지 래퍼를
    # 덧붙이는 경우가 있다. 실제 본문은 항상 <h2>로 시작하므로 그 앞부분은
    # 버리고, 끝에 남은 </body>/</html> 닫는 래퍼도 제거한다.
    start = briefing_html.find("<h2>")
    if start != -1:
        briefing_html = briefing_html[start:]
    while True:
        lowered = briefing_html.rstrip()
        if lowered.lower().endswith("</html>"):
            briefing_html = lowered[: -len("</html>")].rstrip()
        elif lowered.lower().endswith("</body>"):
            briefing_html = lowered[: -len("</body>")].rstrip()
        else:
            briefing_html = lowered
            break

    text_length = len(re.sub(r"<[^>]+>", "", briefing_html))
    print(f"  📝 브리핑 분량: {text_length}자")
    if text_length > 4000:
        print(f"::warning::브리핑이 목표(3,000자)보다 깁니다: {text_length}자")

    return briefing_html


# ─────────────────────────────────────────────────────────────
# 이메일 발송
# ─────────────────────────────────────────────────────────────

def build_html_email(briefing_html: str) -> str:
    today = datetime.now().strftime("%Y년 %m월 %d일")
    week_num = datetime.now().isocalendar()[1]

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: 'Malgun Gothic', 'Apple SD Gothic Neo', Arial, sans-serif; background: #f0f2f5; }}
  .wrap {{ max-width: 720px; margin: 24px auto; background: #fff; border-radius: 10px; overflow: hidden; box-shadow: 0 4px 16px rgba(0,0,0,0.12); }}
  .header {{ background: linear-gradient(135deg, #1428A0 0%, #0a1a6b 100%); padding: 28px 36px; color: #fff; }}
  .header .badge {{ font-size: 11px; background: rgba(255,255,255,0.2); display: inline-block; padding: 3px 10px; border-radius: 12px; margin-bottom: 10px; letter-spacing: 1px; }}
  .header h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 6px; }}
  .header .meta {{ font-size: 13px; opacity: 0.8; }}
  .body {{ padding: 32px 36px; color: #333; line-height: 1.75; }}
  h2 {{ font-size: 16px; color: #1428A0; border-left: 4px solid #1428A0; padding-left: 10px; margin: 28px 0 12px; }}
  h3 {{ font-size: 14px; color: #444; margin: 14px 0 6px; font-weight: 600; }}
  p {{ font-size: 14px; margin-bottom: 10px; color: #444; }}
  ul {{ padding-left: 20px; margin-bottom: 12px; }}
  li {{ font-size: 14px; margin-bottom: 6px; color: #444; }}
  a {{ color: #1428A0; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .footer {{ background: #f7f8fa; border-top: 1px solid #e8eaed; padding: 16px 36px; font-size: 12px; color: #999; display: flex; justify-content: space-between; align-items: center; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div class="badge">SAMSUNG SDI · ESS INTELLIGENCE</div>
    <h1>⚡ ESS 업계 주간 브리핑</h1>
    <div class="meta">{today} &nbsp;|&nbsp; {week_num}주차 &nbsp;|&nbsp; ESS시스템개발</div>
  </div>
  <div class="body">
    {briefing_html}
  </div>
  <div class="footer">
    <span>자동 생성 · Claude AI 기반 뉴스 브리핑 에이전트</span>
    <span>매주 월요일 발송</span>
  </div>
</div>
</body>
</html>"""


def send_email(briefing_html: str, config: dict):
    email_cfg = config["email"]
    today = datetime.now().strftime("%Y.%m.%d")

    recipients = email_cfg["recipient"]
    if isinstance(recipients, str):
        recipients = [recipients]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[ESS 브리핑] {today} 주간 경쟁사·업계 동향"
    msg["From"] = email_cfg["sender"]
    msg["To"] = ", ".join(recipients)

    html_body = build_html_email(briefing_html)
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(email_cfg["smtp_host"], email_cfg["smtp_port"]) as server:
        server.ehlo()
        server.starttls()
        server.login(email_cfg["sender"], email_cfg["password"])
        server.send_message(msg)

    print(f"  ✅ 발송 완료 → {', '.join(recipients)}")


# ─────────────────────────────────────────────────────────────
# 메인
# ─────────────────────────────────────────────────────────────

def main():
    print(f"\n{'='*55}")
    print(f"  ESS 뉴스 브리핑 에이전트 시작")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*55}")

    config = load_config()

    print("\n[1/3] 뉴스 수집 중...")
    news, failed, source_count = collect_all_news()

    if len(failed) * 2 > source_count:
        # 종료 코드 1이면 GitHub Actions에 실패로 표시된다
        sys.exit(f"❌ 출처 {source_count}곳 중 {len(failed)}곳 수집에 실패해 브리핑을 보내지 않습니다.")
    if failed:
        # GitHub Actions 실행 화면에 경고로 표시된다
        print(f"::warning::수집 실패 {len(failed)}/{source_count}곳: {', '.join(failed)}")

    if sum(len(v) for v in news.values()) == 0:
        print("⚠️  최근 기사가 없어 브리핑을 보내지 않습니다.")
        return

    print("\n[2/3] AI 분석 및 브리핑 생성 중...")
    briefing = generate_briefing(news, config)

    print("\n[3/3] 이메일 발송 중...")
    send_email(briefing, config)

    print(f"\n{'='*55}")
    print("  완료!")
    print(f"{'='*55}\n")


if __name__ == "__main__":
    main()
