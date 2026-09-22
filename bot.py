import feedparser
import requests
import json
import shutil
import subprocess
import time
import os
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from bs4 import BeautifulSoup

# ===== 設定 =====
RSS_URL = "https://androiddagashi.github.io/feed.xml"
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")  # GitHub Actions対応
SUMMARY_WEBHOOK_URL = os.environ.get("DISCORD_SUMMARY_WEBHOOK_URL")  # 要約投稿先の別チャンネル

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
    return {"sent_ids": []}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ===== Discord送信 =====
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

    while True:
        res = requests.post(WEBHOOK_URL, json=payload, timeout=10)

        if res.status_code == 429:
            retry = res.json().get("retry_after", 1)
            print(f"Rate limited. Retry after {retry}s")
            time.sleep(retry)
            continue

        if res.status_code >= 300:
            print("Send failed:", res.status_code, res.text)

        break


def send_discord_message(webhook_url: str, content: str):
    """埋め込みなしのシンプルなテキストメッセージを送信（エラー通知用）"""
    while True:
        res = requests.post(webhook_url, json={"content": content[:2000]}, timeout=10)

        if res.status_code == 429:
            retry = res.json().get("retry_after", 1)
            print(f"Rate limited. Retry after {retry}s")
            time.sleep(retry)
            continue

        if res.status_code >= 300:
            print("Send failed:", res.status_code, res.text)

        break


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

    while True:
        res = requests.post(SUMMARY_WEBHOOK_URL, json=payload, timeout=10)

        if res.status_code == 429:
            retry = res.json().get("retry_after", 1)
            print(f"Rate limited. Retry after {retry}s")
            time.sleep(retry)
            continue

        if res.status_code >= 300:
            print("Send failed:", res.status_code, res.text)

        break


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


def summarize_with_claude(title: str, link: str, article_text: str):
    """
    Claude Code CLI（`claude -p`）を使って要約する。
    戻り値: (summary, error_message)
    成功時は (要約文, None)、失敗時は (None, ユーザー向けエラーメッセージ)
    """
    if shutil.which("claude") is None:
        return None, "claude CLIが見つかりません（GitHub Actionsのインストール手順を確認してください）"

    if not CLAUDE_CODE_OAUTH_TOKEN:
        return None, "CLAUDE_CODE_OAUTH_TOKENが設定されていません（`claude setup-token`で発行してください）"

    prompt = (
        "以下はAndroid開発者向けニュースダイジェストの記事です。"
        "日本語で3〜5行程度に要約してください。前置きや見出しは不要で、要約本文のみを出力してください。"
        "ファイルの読み書きやコマンド実行などのツールは使わず、テキストのみで回答してください。\n\n"
        f"タイトル: {title}\n\n"
        f"本文:\n{article_text}"
    )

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
            timeout=CLAUDE_CLI_TIMEOUT,
            cwd="/tmp",  # 記事本文の要約のみを行うため、リポジトリ外で実行する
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

    summary = (data.get("result") or "").strip()
    if not summary:
        return None, "Claudeから要約テキストが返されませんでした"
    return summary, None


# ===== メイン処理 =====
def main():
    if not WEBHOOK_URL:
        print("Webhook URL not set")
        return

    state = load_state()
    sent_ids = set(state["sent_ids"])

    feed = feedparser.parse(RSS_URL)
    if not feed.entries:
        print("Feed empty")
        return

    # 初回実行時は送信しない
    if not STATE_FILE.exists():
        print("First run: skip sending")
        ids = [entry.id for entry in feed.entries[:CHECK_ENTRIES]]
        save_state({"sent_ids": ids})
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
        trimmed = list(sent_ids)[-50:]
        save_state({"sent_ids": trimmed})
        print(f"{new_count} articles sent")
    else:
        print("No new articles")


if __name__ == "__main__":
    main()