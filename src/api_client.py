"""
マネーフォワード クラウド会計 APIクライアント
APIドキュメント: https://developers.api-accounting.moneyforward.com/
"""

from __future__ import annotations

from datetime import date
from typing import Any

import requests

BASE_URL = "https://api-accounting.moneyforward.com"


class MFAccountingClient:
    """マネーフォワード クラウド会計 APIクライアント"""

    def __init__(self, access_token: str):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
        )

    def _get(self, path: str, params: dict = None) -> Any:
        resp = self.session.get(f"{BASE_URL}{path}", params=params, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, body: dict) -> Any:
        resp = self.session.post(f"{BASE_URL}{path}", json=body, timeout=30)
        resp.raise_for_status()
        return resp.json()

    # -------------------------
    # 事業者情報
    # -------------------------

    def get_office(self) -> dict:
        """事業者情報と会計期間を取得"""
        return self._get("/api/v3/offices")

    # -------------------------
    # 勘定科目
    # -------------------------

    def get_accounts(self) -> list[dict]:
        """勘定科目一覧を取得"""
        result = self._get("/api/v3/accounts")
        return result.get("accounts", [])

    def find_account_by_name(self, name: str, accounts: list[dict]) -> str | None:
        """勘定科目名からIDを検索"""
        for acc in accounts:
            if acc.get("name") == name:
                return acc["id"]
        return None

    # -------------------------
    # 税区分
    # -------------------------

    def get_taxes(self) -> list[dict]:
        """税区分一覧を取得"""
        result = self._get("/api/v3/taxes")
        return result.get("taxes", [])

    def find_tax_by_name(self, name: str, taxes: list[dict]) -> str | None:
        """税区分名からIDを検索"""
        for tax in taxes:
            if tax.get("name") == name:
                return tax["id"]
        return None

    # -------------------------
    # 取引先
    # -------------------------

    def get_trade_partners(self) -> list[dict]:
        """取引先一覧を取得"""
        result = self._get("/api/v3/trade_partners")
        return result.get("trade_partners", [])

    def find_trade_partner_by_name(self, name: str, partners: list[dict]) -> str | None:
        for p in partners:
            if p.get("name") == name:
                return p.get("code")  # trade_partner_codeを使用
        return None

    # -------------------------
    # 連携口座
    # -------------------------

    def get_connected_accounts(self) -> list[dict]:
        """
        連携サービス（銀行・カード口座）一覧を取得
        返却例: [{"id": "BowMhLn...", "name": "住信SBIネット銀行"}, ...]
        """
        result = self._get("/api/v3/connected_accounts")
        return result.get("connected_accounts", [])

    # -------------------------
    # 明細（取引）
    # -------------------------

    def post_transactions(
        self,
        connected_account_id: str,
        transactions: list[dict],
    ) -> dict:
        """
        明細を一括登録する（CSVから取り込んだ明細をAPIに送信）

        transactions の各要素:
        {
            "date":    "2025-04-01",  # 取引日
            "value":   1000,          # 金額（正の整数）
            "side":    "EXPENSE",     # "EXPENSE"=支出, "INCOME"=収入
            "content": "摘要",        # 明細の説明
            "memo":    ""             # メモ（任意）
        }
        """
        body = {
            "connected_account_id": connected_account_id,
            "transactions": transactions,
        }
        return self._post("/api/v3/transactions", body)

    # -------------------------
    # 仕訳
    # -------------------------

    def create_journal(self, journal_data: dict) -> dict:
        """
        仕訳を1件登録する

        journal_data の形式（CRUDJournalRequest）:
        {
            "journal": {
                "transaction_date": "2025-04-01",
                "journal_type": "journal_entry",
                "memo": "振込手数料",
                "branches": [
                    {
                        "debitor": {
                            "value": 1000,
                            "tax_id": "xxx",
                            "account_id": "yyy"
                        },
                        "creditor": {
                            "value": 1000,
                            "tax_id": "xxx",
                            "account_id": "zzz"
                        }
                    }
                ]
            }
        }
        """
        return self._post("/api/v3/journals", journal_data)

    def get_journals(
        self,
        start_date: date | None = None,
        end_date: date | None = None,
        page: int = 1,
    ) -> dict:
        """仕訳一覧を取得（start_date または end_date のどちらか必須）"""
        params: dict[str, Any] = {"page": page}
        if start_date:
            params["start_date"] = start_date.isoformat()
        if end_date:
            params["end_date"] = end_date.isoformat()
        return self._get("/api/v3/journals", params=params)
