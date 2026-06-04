"""
マネーフォワード クラウド会計 OAuth 2.0 認証モジュール
"""

import json
import time
import webbrowser
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlencode, urlparse, parse_qs

import requests

TOKEN_FILE = Path(__file__).parent.parent / "data" / "token.json"
AUTHORIZE_URL = "https://api.biz.moneyforward.com/authorize"
TOKEN_URL = "https://api.biz.moneyforward.com/token"
REDIRECT_URI = "http://localhost:8080/callback"
SCOPE = (
    "mfc/accounting/offices.read "
    "mfc/accounting/accounts.read "
    "mfc/accounting/journal.read "
    "mfc/accounting/journal.write "
    "mfc/accounting/taxes.read "
    "mfc/accounting/trade_partners.read "
    "mfc/accounting/connected_account.read "
    "mfc/accounting/transaction.write"
)


class CallbackHandler(BaseHTTPRequestHandler):
    """OAuth コールバックを受け取るHTTPハンドラー"""

    auth_code = None

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/callback":
            params = parse_qs(parsed.query)
            if "code" in params:
                CallbackHandler.auth_code = params["code"][0]
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    "<html><body><h2>認証成功！このウィンドウを閉じてください。</h2></body></html>".encode("utf-8")
                )
            else:
                self.send_response(400)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # アクセスログを抑制


class MFAuth:
    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: dict | None = None

    def get_access_token(self) -> str:
        """有効なアクセストークンを返す（必要に応じてリフレッシュ）"""
        token = self._load_token()
        if token and not self._is_expired(token):
            return token["access_token"]
        if token and token.get("refresh_token"):
            return self._refresh_token(token["refresh_token"])
        return self._authorize()

    def _authorize(self) -> str:
        """ブラウザでOAuth認証を行いアクセストークンを取得"""
        params = {
            "client_id": self.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
        }
        auth_url = f"{AUTHORIZE_URL}?{urlencode(params)}"
        print(f"\nブラウザで認証ページを開きます...\n{auth_url}\n")
        webbrowser.open(auth_url)

        # ローカルサーバーでコールバックを待機
        server = HTTPServer(("localhost", 8080), CallbackHandler)
        print("認証待機中... (ブラウザで承認してください)")
        while CallbackHandler.auth_code is None:
            server.handle_request()

        code = CallbackHandler.auth_code
        CallbackHandler.auth_code = None
        return self._exchange_code(code)

    def _exchange_code(self, code: str) -> str:
        """認証コードをトークンに交換（Basic認証でclient_id/secretを送信）"""
        resp = requests.post(
            TOKEN_URL,
            auth=(self.client_id, self.client_secret),  # Basic認証
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        resp.raise_for_status()
        token = resp.json()
        token["expires_at"] = time.time() + token.get("expires_in", 7200)
        self._save_token(token)
        print("認証成功！トークンを保存しました。")
        return token["access_token"]

    def _refresh_token(self, refresh_token: str) -> str:
        """リフレッシュトークンでアクセストークンを更新（Basic認証）"""
        resp = requests.post(
            TOKEN_URL,
            auth=(self.client_id, self.client_secret),  # Basic認証
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        if resp.status_code == 401:
            print("リフレッシュトークンが無効です。再認証します。")
            return self._authorize()
        resp.raise_for_status()
        token = resp.json()
        token["expires_at"] = time.time() + token.get("expires_in", 7200)
        self._save_token(token)
        return token["access_token"]

    def _is_expired(self, token: dict) -> bool:
        return time.time() >= token.get("expires_at", 0) - 60

    def _load_token(self) -> dict | None:
        if TOKEN_FILE.exists():
            with open(TOKEN_FILE, encoding="utf-8") as f:
                return json.load(f)
        return None

    def _save_token(self, token: dict):
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(token, f, ensure_ascii=False, indent=2)
