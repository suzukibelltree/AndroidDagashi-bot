import feedparser
import requests
import json
import shutil
import subprocess
import time
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import warnings

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

# ===== 設定 =====
RSS_URL = "https://androiddagashi.github.io/feed.xml"
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")  # GitHub Actions対応
SUMMARY_WEBHOOK_URL = os.environ.get("DISCORD_SUMMARY_WEBHOOK_URL")  # 要約投稿先の別チャンネル
AI_WEBHOOK_URL = os.environ.get("DISCORD_AI_WEBHOOK_URL")  # AI開発週次ダイジェストの投稿先チャンネル

# Claude Code CLI（`claude setup-token`で発行したOAuthトークンを使用。Pro/Max/Team/Enterprise
# サブスクリプションの利用枠で動作するため、別途APIキーの課金は不要）
CLAUDE_CODE_OAUTH_TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
CLAUDE_CLI_TIMEOUT = 120
ARTICLE_TEXT_LIMIT = 8000  # Claudeに渡す本文の文字数上限

STATE_FILE = Path("state.json")
SEND_INTERVAL = 0.7
MAX_LINKS = 1000
CHECK_ENTRIES = 1

# ===== AI開発ダイジェスト設定 =====
# 週1回の実行で1週間分の人気記事を拾えるよう、人気順・期間指定で取得できるソースを使う
# （Zenn/Qiitaのタグ別RSSは最新20件程度しか返さないため不向き。Qiitaの人気記事ははてブ経由で拾う）
AI_SOURCES = [
    # はてなブックマーク: タグ検索 + ブックマーク数で足切り
    {"type": "hatena", "name": "はてブ AI", "url": "https://b.hatena.ne.jp/q/AI?target=tag&users=50&mode=rss&sort=recent"},
    {"type": "hatena", "name": "はてブ LLM", "url": "https://b.hatena.ne.jp/q/LLM?target=tag&users=30&mode=rss&sort=recent"},
    {"type": "hatena", "name": "はてブ 生成AI", "url": "https://b.hatena.ne.jp/q/生成AI?target=tag&users=30&mode=rss&sort=recent"},
    {"type": "hatena", "name": "はてブ ClaudeCode", "url": "https://b.hatena.ne.jp/q/ClaudeCode?target=tag&users=20&mode=rss&sort=recent"},
    # Zenn: トピック別の週間人気記事（非公式JSON API）
    {"type": "zenn", "name": "Zenn ai", "topic": "ai"},
    {"type": "zenn", "name": "Zenn llm", "topic": "llm"},
    {"type": "zenn", "name": "Zenn claudecode", "topic": "claudecode"},
    {"type": "zenn", "name": "Zenn 生成ai", "topic": "生成ai"},
]
AI_LOOKBACK_DAYS = 7
# Claudeに渡す候補記事数（ソース種別ごと・人気順）。はてブのusers数とZennのいいね数は
# 尺度が異なるため、混ぜて並べずに種別ごとに枠を設ける
AI_CANDIDATES_PER_TYPE = {"hatena": 20, "zenn": 15}
AI_SENT_LIMIT = 500  # 既出URLとして保持する件数
AI_CLI_TIMEOUT = 300


# ===== URL正規化 =====
def normalize_url(url: str):
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


# ===== 永続化 =====
def load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if content:
                return json.loads(content)
    return {"sent_ids": [], "ai_sent_urls": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ===== Discord送信 =====
def post_discord(webhook_url: str, payload: dict):
    while True:
        res = requests.post(webhook_url, json=payload, timeout=10)

        if res.status_code == 429:
            retry = res.json().get("retry_after", 1)
            print(f"Rate limited. Retry after {retry}s")
            time.sleep(retry)
            continue

        if res.status_code >= 300:
            print("Send failed:", res.status_code, res.text)

        break


def send_discord(title: str, link: str, summary: str):
    payload = {
        "embeds": [
            {
                "title": title,
                "url": link,
                "description": summary[:200],  # 長すぎ防止
                "footer": {"text": "AndroidDagashi Bot"},
                "color": 0x3DDC84,
            }
        ]
    }
    post_discord(WEBHOOK_URL, payload)


def send_discord_message(webhook_url: str, content: str):
    """埋め込みなしのシンプルなテキストメッセージを送信（エラー通知用）"""
    post_discord(webhook_url, {"content": content[:2000]})


def send_discord_summary(title: str, link: str, summary: str):
    payload = {
        "embeds": [
            {
                "title": f"📝 {title} の要約",
                "url": link,
                "description": summary[:4000],
                "footer": {"text": "AndroidDagashi Bot (Claude要約)"},
                "color": 0x5865F2,
            }
        ]
    }
    post_discord(SUMMARY_WEBHOOK_URL, payload)


# ===== 記事本文取得 =====
def fetch_article_text(link: str) -> str:
    res = requests.get(link, timeout=10)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")
    main = soup.find("main") or soup.find("article") or soup.body
    text = main.get_text(separator="\n", strip=True) if main else ""
    return text[:ARTICLE_TEXT_LIMIT]


# ===== Claude要約（Claude Code CLI経由） =====
def _classify_claude_cli_error(raw: str) -> str:
    """CLIの標準エラー/応答テキストから、ユーザー向けの日本語エラーメッセージを組み立てる"""
    lowered = raw.lower()

    if any(k in lowered for k in ["credit balance", "insufficient", "billing"]):
        return f"Claude APIのクレジット（トークン）が不足しています。プランの契約状況を確認してください\n詳細: {raw[:300]}"

    if any(k in lowered for k in ["subscription", "plan required", "upgrade"]):
        return f"Claudeのプラン（サブスクリプション）が有効ではない可能性があります。契約状況を確認してください\n詳細: {raw[:300]}"

    if "rate limit" in lowered or "429" in lowered:
        return f"Claudeのレート制限に達しました（しばらくしてから再試行してください）\n詳細: {raw[:300]}"

    if any(k in lowered for k in ["unauthorized", "authentication", "401", "invalid token", "invalid_grant"]):
        return f"Claude Code OAuthトークンが無効です（CLAUDE_CODE_OAUTH_TOKENを`claude setup-token`で再発行してください）\n詳細: {raw[:300]}"

    return f"Claudeでの要約に失敗しました\n詳細: {raw[:300]}"


def run_claude(prompt: str, timeout: int = CLAUDE_CLI_TIMEOUT):
    """
    Claude Code CLI（`claude -p`）にプロンプトを渡してテキスト応答を得る。
    戻り値: (text, error_message)
    成功時は (応答テキスト, None)、失敗時は (None, ユーザー向けエラーメッセージ)
    """
    if shutil.which("claude") is None:
        return None, "claude CLIが見つかりません（GitHub Actionsのインストール手順を確認してください）"

    if not CLAUDE_CODE_OAUTH_TOKEN:
        return None, "CLAUDE_CODE_OAUTH_TOKENが設定されていません（`claude setup-token`で発行してください）"

    cmd = [
        "claude", "-p", prompt,
        "--output-format", "json",
        "--model", CLAUDE_MODEL,
        "--max-turns", "1",
    ]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd="/tmp",  # テキスト処理のみを行うため、リポジトリ外で実行する
        )
    except FileNotFoundError:
        return None, "claude CLIが見つかりません（GitHub Actionsのインストール手順を確認してください）"
    except subprocess.TimeoutExpired:
        return None, "Claude CLIの応答がタイムアウトしました"

    if res.returncode != 0:
        raw = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        return None, _classify_claude_cli_error(raw)

    stdout = res.stdout.strip()
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        if stdout:
            return stdout, None
        return None, "Claude CLIから空の応答が返されました"

    if data.get("is_error"):
        raw = data.get("result") or json.dumps(data, ensure_ascii=False)
        return None, _classify_claude_cli_error(raw)

    text = (data.get("result") or "").strip()
    if not text:
        return None, "Claudeからテキストが返されませんでした"
    return text, None


def summarize_with_claude(title: str, link: str, article_text: str):
    prompt = (
        "以下はAndroid開発者向けニュースダイジェストの記事です。"
        "日本語で3〜5行程度に要約してください。前置きや見出しは不要で、要約本文のみを出力してください。"
        "ファイルの読み書きやコマンド実行などのツールは使わず、テキストのみで回答してください。\n\n"
        f"タイトル: {title}\n\n"
        f"本文:\n{article_text}"
    )
    return run_claude(prompt)


# ===== AI開発ダイジェスト =====
def _parse_struct_time(st):
    if not st:
        return None
    return datetime(*st[:6], tzinfo=timezone.utc)


def fetch_hatena_articles(source: dict):
    feed = feedparser.parse(source["url"])
    articles = []
    for e in feed.entries:
        published = _parse_struct_time(e.get("updated_parsed") or e.get("published_parsed"))
        try:
            score = int(e.get("hatena_bookmarkcount", 0))
        except ValueError:
            score = 0
        articles.append({
            "title": e.get("title", ""),
            "url": e.get("link", ""),
            "description": BeautifulSoup(e.get("summary", ""), "html.parser").get_text(strip=True)[:200],
            "published": published,
            "score": score,
            "score_label": f"{score} users",
            "source": source["name"],
            "type": "hatena",
        })
    return articles


def fetch_zenn_articles(source: dict):
    res = requests.get(
        "https://zenn.dev/api/articles",
        params={"topicname": source["topic"], "order": "weekly", "count": 30},
        timeout=10,
    )
    res.raise_for_status()
    articles = []
    for a in res.json().get("articles", []):
        try:
            published = datetime.fromisoformat(a.get("published_at", ""))
        except ValueError:
            published = None
        score = int(a.get("liked_count") or 0)
        articles.append({
            "title": a.get("title", ""),
            "url": "https://zenn.dev" + a.get("path", ""),
            "description": "",
            "published": published,
            "score": score,
            "score_label": f"{score} likes",
            "source": source["name"],
            "type": "zenn",
        })
    return articles


AI_FETCHERS = {"hatena": fetch_hatena_articles, "zenn": fetch_zenn_articles}


def collect_ai_articles(exclude_urls: set):
    """全ソースから直近AI_LOOKBACK_DAYS日の記事を集め、URLで重複排除して人気順に返す"""
    since = datetime.now(timezone.utc) - timedelta(days=AI_LOOKBACK_DAYS)
    merged = {}

    for source in AI_SOURCES:
        try:
            articles = AI_FETCHERS[source["type"]](source)
        except Exception as e:
            print(f"Failed to fetch {source['name']}: {e}")
            continue

        for a in articles:
            if not a["url"] or not a["title"]:
                continue
            if a["published"] is None or a["published"] < since:
                continue
            key = normalize_url(a["url"])
            if key in exclude_urls:
                continue
            # 同じ記事が複数ソースに出たらスコアの高い方を残す
            if key not in merged or a["score"] > merged[key]["score"]:
                merged[key] = {**a, "url": key}

    return sorted(merged.values(), key=lambda a: a["score"], reverse=True)


def select_ai_candidates(articles: list):
    """ソース種別ごとに人気上位を選ぶ（articlesは人気順の前提）"""
    candidates = []
    for source_type, quota in AI_CANDIDATES_PER_TYPE.items():
        candidates += [a for a in articles if a["type"] == source_type][:quota]
    return candidates


def build_ai_digest(articles: list):
    lines = []
    for i, a in enumerate(articles, 1):
        line = f"{i}. {a['title']}\n   URL: {a['url']}\n   人気: {a['score_label']}（{a['source']}）"
        if a["description"]:
            line += f"\n   概要: {a['description']}"
        lines.append(line)

    prompt = (
        "以下は今週、日本の技術コミュニティ（はてなブックマーク・Zenn）で注目されたAI開発関連の記事一覧です。"
        "これをもとに、AIを活用する開発者向けの「今週のAI開発トピック」ダイジェストを日本語で作成してください。\n\n"
        "要件:\n"
        "- 記事を3〜6個のテーマにまとめ、各テーマに `**テーマ名**` の見出しを付ける\n"
        "- 各テーマで、今週の動きや論点を2〜3文で説明し、続けて関連記事を `- [記事タイトル](URL)` の形式で1〜3件挙げる\n"
        "- 対象は「AIを使った開発」「AIを組み込むアプリ開発」に役立つ話題に絞る"
        "（例: AIコーディングツールやエージェントの活用法、開発ワークフロー、新モデル・APIの開発者向けの動き、LLMアプリの実装ノウハウ）\n"
        "- 企業のサービス発表、ビジネス・雇用・社会・教育・著作権などの一般ニュースは、開発者に直接関係しない限り含めない\n"
        "- その中で人気が高く、開発実務に役立つ記事を優先する\n"
        "- URLは一覧に記載されたものをそのまま使い、新しく作らない\n"
        "- 全体で3500文字以内。前置きや締めの挨拶は不要で、ダイジェスト本文のみを出力する\n"
        "- ファイルの読み書きやコマンド実行などのツールは使わず、テキストのみで回答する\n\n"
        "記事一覧:\n" + "\n".join(lines)
    )
    return run_claude(prompt, timeout=AI_CLI_TIMEOUT)


def _split_for_embeds(text: str, limit: int = 4000):
    """Discordの埋め込み説明文の上限に収まるよう、行単位で分割する"""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit and current:
            chunks.append(current)
            current = ""
        current += line[:limit]
    if current.strip():
        chunks.append(current)
    return chunks


def send_ai_digest(digest: str, period_label: str):
    chunks = _split_for_embeds(digest)
    for i, chunk in enumerate(chunks):
        embed = {
            "description": chunk,
            "color": 0xD97757,
        }
        if i == 0:
            embed["title"] = f"🤖 今週のAI開発トピック（{period_label}）"
        if i == len(chunks) - 1:
            embed["footer"] = {"text": "AndroidDagashi Bot (はてブ / Zenn + Claude要約)"}
        post_discord(AI_WEBHOOK_URL, {"embeds": [embed]})
        time.sleep(SEND_INTERVAL)


def run_ai_digest(state: dict):
    if not AI_WEBHOOK_URL:
        print("AI webhook URL not set: skip AI digest")
        return

    sent_urls = state.get("ai_sent_urls", [])
    articles = collect_ai_articles(set(sent_urls))
    if not articles:
        print("No AI articles found")
        return

    candidates = select_ai_candidates(articles)
    print(f"AI digest: {len(articles)} articles found, {len(candidates)} passed to Claude")

    digest, error_message = build_ai_digest(candidates)
    if not digest:
        print("AI digest failed:", error_message)
        send_discord_message(AI_WEBHOOK_URL, f"⚠️ AI開発ダイジェストの作成に失敗しました\n{error_message}")
        return

    today = datetime.now(timezone(timedelta(hours=9))).date()
    start = today - timedelta(days=AI_LOOKBACK_DAYS)
    send_ai_digest(digest, f"{start:%m/%d}〜{today:%m/%d}")

    # 候補に渡した記事は既出扱いにして、翌週のダイジェストで重複させない
    sent_urls = sent_urls + [a["url"] for a in candidates]
    state["ai_sent_urls"] = sent_urls[-AI_SENT_LIMIT:]
    print("AI digest sent")


# ===== メイン処理 =====
def run_dagashi(state: dict):
    if not WEBHOOK_URL:
        print("Webhook URL not set")
        return

    sent_ids = set(state.get("sent_ids", []))

    feed = feedparser.parse(RSS_URL)
    if not feed.entries:
        print("Feed empty")
        return

    new_count = 0

    for entry in feed.entries[:CHECK_ENTRIES]:
        entry_id = entry.id
        title = entry.title
        link = entry.link
        summary = entry.get("summary", "")

        if entry_id in sent_ids:
            continue

        print("Send:", title)
        send_discord(title, link, summary)

        if SUMMARY_WEBHOOK_URL:
            try:
                article_text = fetch_article_text(link)
            except Exception as e:
                article_text = ""
                print(f"Failed to fetch article text: {e}")

            claude_summary, error_message = summarize_with_claude(
                title, link, article_text or summary
            )

            if claude_summary:
                print("Send summary:", title)
                send_discord_summary(title, link, claude_summary)
            else:
                print("Summarize failed:", error_message)
                send_discord_message(
                    SUMMARY_WEBHOOK_URL,
                    f"⚠️ 「{title}」の要約に失敗しました\n{error_message}",
                )
        else:
            print("Summary webhook URL not set: skip summarization")

        sent_ids.add(entry_id)
        new_count += 1

        time.sleep(SEND_INTERVAL)

    if new_count > 0:
        state["sent_ids"] = list(sent_ids)[-50:]
        print(f"{new_count} articles sent")
    else:
        print("No new articles")


def main():
    # 初回実行時は送信しない
    if not STATE_FILE.exists():
        print("First run: skip sending")
        feed = feedparser.parse(RSS_URL)
        ids = [entry.id for entry in feed.entries[:CHECK_ENTRIES]]
        save_state({"sent_ids": ids, "ai_sent_urls": []})
        return

    state = load_state()

    run_dagashi(state)
    run_ai_digest(state)

    save_state(state)


if __name__ == "__main__":
    main()
