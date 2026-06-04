"""
マネーフォワード クラウド会計 Playwrightスクレイパー

役割:
 1. MFクラウド会計にログインしてセッションを確立
 2. /api/v1/account_transactions/journalizing_suggestions から未処理明細を取得
 3. 「登録」ボタン押下時のAPIエンドポイント・ペイロードを特定して仕訳を登録
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright, Request, Response

BASE_URL = "https://accounting.moneyforward.com"
SESSION_FILE = Path(__file__).parent.parent / "data" / "session.json"


class MFWebScraper:
    def __init__(self, email: str, password: str, headless: bool = False):
        self.email = email
        self.password = password
        self.headless = headless
        self._register_endpoint: str | None = None
        self._register_payload_template: dict | None = None
        self._csrf_token: str | None = None

    def run(self, task_fn, **kwargs):
        """Playwrightブラウザを起動してタスクを実行"""
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.headless)
            context = browser.new_context()

            # 保存済みセッションがあれば復元
            if SESSION_FILE.exists():
                context = browser.new_context(storage_state=str(SESSION_FILE))

            page = context.new_page()
            try:
                # ログイン確認
                if not self._is_logged_in(page):
                    self._login(page)
                    # セッション保存
                    SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
                    context.storage_state(path=str(SESSION_FILE))

                result = task_fn(page, **kwargs)
            finally:
                browser.close()
            return result

    def _is_logged_in(self, page: Page) -> bool:
        """ログイン済みかチェック"""
        page.goto(f"{BASE_URL}/transaction_journals", timeout=30000)
        return "login" not in page.url and "sign_in" not in page.url

    def _login(self, page: Page):
        """MFクラウド会計にログイン"""
        print("ログイン中...")
        page.goto("https://id.moneyforward.com/sign_in")
        page.wait_for_load_state("networkidle")

        # メールアドレス入力
        page.fill('input[type="email"], input[name="email"], #email', self.email)
        page.click('button[type="submit"], input[type="submit"]')
        page.wait_for_load_state("networkidle")

        # パスワード入力
        page.fill('input[type="password"], input[name="password"], #password', self.password)
        page.click('button[type="submit"], input[type="submit"]')
        page.wait_for_url(f"{BASE_URL}/**", timeout=30000)
        print("ログイン成功！")

    def get_unprocessed_transactions(self) -> list[dict]:
        """未処理明細を全件取得"""
        def _fetch(page: Page) -> list[dict]:
            page.goto(f"{BASE_URL}/transaction_journals")
            page.wait_for_load_state("networkidle")

            all_items = []
            offset = 0
            per_page = 100

            while True:
                url = (
                    f"{BASE_URL}/api/v1/account_transactions/journalizing_suggestions"
                    f"?sort_by_recognized_at=asc&per_page={per_page}&offset={offset}"
                )
                # fetchでセッションCookieを使って内部APIを呼び出す
                result = page.evaluate(f"""
                    fetch('{url}', {{
                        headers: {{
                            'Accept': 'application/json',
                            'X-Requested-With': 'XMLHttpRequest'
                        }}
                    }}).then(r => r.json()).then(d => JSON.stringify(d))
                """)

                # Promiseを待つ（evaluate はasyncを直接扱えないため少し待機）
                time.sleep(1)
                result = page.evaluate(f"""
                    (async () => {{
                        const r = await fetch('{url}', {{
                            headers: {{
                                'Accept': 'application/json',
                                'X-Requested-With': 'XMLHttpRequest'
                            }}
                        }});
                        return await r.json();
                    }})()
                """)

                items = result.get("account_transactions", []) if isinstance(result, dict) else []
                if not items:
                    break
                all_items.extend(items)
                if len(items) < per_page:
                    break
                offset += per_page

            return all_items

        return self.run(_fetch)

    def discover_register_endpoint(self) -> dict:
        """
        登録ボタンのAPIエンドポイントとペイロードを特定する。
        ネットワーク傍受で「登録」押下時のリクエストをキャプチャ。
        注意: この関数は最初の1件を実際に登録するため、テスト用データで実行してください。
        """
        captured = {}

        def _discover(page: Page) -> dict:
            # APIリクエストを傍受
            def on_request(request: Request):
                if "/api/v1/" in request.url and request.method in ("POST", "PUT", "PATCH"):
                    try:
                        captured["url"] = request.url
                        captured["method"] = request.method
                        captured["headers"] = dict(request.headers)
                        captured["post_data"] = request.post_data
                    except Exception:
                        pass

            page.on("request", on_request)
            page.goto(f"{BASE_URL}/transaction_journals")
            page.wait_for_load_state("networkidle")

            # 最初の「登録」ボタンをクリック
            register_btn = page.locator('button:has-text("登録")').first
            if register_btn.count() > 0:
                register_btn.click()
                page.wait_for_timeout(3000)

            return captured

        return self.run(_discover)

    def register_journal_via_ui(
        self,
        transactions: list[dict],
        rule_engine,
        account_map: dict,
        tax_map: dict,
        dry_run: bool = False,
    ) -> dict:
        """
        未処理明細に仕訳を登録する（UI操作）

        transactions: get_unprocessed_transactionsの戻り値
        rule_engine: RuleEngineインスタンス
        account_map: {"勘定科目名": "selector_value"} のマッピング
        tax_map: {"税区分名": "selector_value"} のマッピング
        """
        results = {"created": 0, "skipped": 0, "errors": []}

        def _register(page: Page) -> dict:
            page.goto(f"{BASE_URL}/transaction_journals")
            page.wait_for_load_state("networkidle")

            for tx in transactions:
                item = {
                    "description": tx.get("remark") or tx.get("description", ""),
                    "amount": tx.get("amount", 0),
                    "recognized_at": tx.get("recognized_at", ""),
                }
                rule = rule_engine.match(item)
                if rule is None:
                    print(f"  [未マッチ] {item['recognized_at']} {item['description']} {item['amount']}円")
                    results["skipped"] += 1
                    continue

                print(
                    f"  [{'DRY-RUN' if dry_run else '登録'}] "
                    f"{item['recognized_at']} {item['description']} {item['amount']}円 "
                    f"→ {rule.debit_account}/{rule.credit_account}"
                )
                if not dry_run:
                    try:
                        self._submit_journal_via_api(
                            page, tx, rule, account_map, tax_map
                        )
                        results["created"] += 1
                    except Exception as e:
                        print(f"    [ERROR] {e}")
                        results["errors"].append(str(e))
                else:
                    results["created"] += 1

            return results

        return self.run(_register)

    def _submit_journal_via_api(
        self, page: Page, tx: dict, rule, account_map: dict, tax_map: dict
    ):
        """
        内部APIを使って仕訳を登録する

        登録エンドポイント:
        POST /api/v1/account_transactions/journalizing_configurations/sync
        または対応するエンドポイント（_discover_endpointで特定）
        """
        # CSRFトークン取得
        csrf = page.evaluate("""
            document.querySelector('meta[name="csrf-token"]')?.content || ''
        """)

        payload = self._build_journal_payload(tx, rule, account_map, tax_map)

        result = page.evaluate(f"""
            (async () => {{
                const r = await fetch('/api/v1/account_transactions/journalizing_configurations', {{
                    method: 'POST',
                    headers: {{
                        'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'X-CSRF-Token': '{csrf}',
                        'X-Requested-With': 'XMLHttpRequest'
                    }},
                    body: JSON.stringify({json.dumps(payload)})
                }});
                const data = await r.json();
                return {{ status: r.status, body: data }};
            }})()
        """)

        if isinstance(result, dict) and result.get("status") not in (200, 201):
            raise RuntimeError(f"API登録失敗: status={result.get('status')} body={result.get('body')}")

    def _build_journal_payload(self, tx: dict, rule, account_map: dict, tax_map: dict) -> dict:
        """仕訳登録APIのペイロードを構築"""
        debit_id = account_map.get(rule.debit_account, "")
        credit_id = account_map.get(rule.credit_account, "")
        tax_id = tax_map.get(rule.tax, "")

        return {
            "account_transaction_id": tx.get("id"),
            "debit_account_item_id": debit_id,
            "credit_account_item_id": credit_id,
            "tax_id": tax_id,
            "recognized_at": tx.get("recognized_at"),
            "amount": abs(tx.get("amount", 0)),
            "remark": tx.get("remark", ""),
        }
