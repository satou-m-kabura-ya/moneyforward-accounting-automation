"""
仕訳ルールエンジン
YAML設定ファイルからルールを読み込み、取引明細に適用する
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


def _normalize(text: str) -> str:
    """全角→半角・カタカナ→ひらがな不要・大文字→小文字に正規化"""
    # NFKC: 全角英数字→半角、全角カタカナ→半角カタカナ等
    normalized = unicodedata.normalize("NFKC", text)
    return normalized.lower()


@dataclass
class JournalRule:
    """仕訳ルール"""

    name: str
    # マッチ条件
    keywords: list[str]          # 摘要に含まれるキーワード（OR条件）
    amount_min: int | None       # 金額下限（任意）
    amount_max: int | None       # 金額上限（任意）
    transaction_type: str | None # "expense"=支出, "income"=収入, None=両方

    # 仕訳設定
    debit_account: str           # 借方勘定科目名
    credit_account: str          # 貸方勘定科目名
    tax: str                     # 税区分名
    memo_template: str           # 摘要テンプレート（{description} などのプレースホルダー可）
    partner: str | None          # 取引先名（任意）
    priority: int                # 優先度（数値が大きいほど優先）

    # 除外フラグ
    exclude: bool = False        # True のとき手動確認に回す（自動仕訳しない）
    exclude_reason: str = ""     # 除外理由（ログ表示用）


class RuleEngine:
    def __init__(self, rules_path: str | Path):
        self.rules: list[JournalRule] = []
        self.exclusions: list[JournalRule] = []
        self._load(rules_path)

    def _load(self, path: str | Path):
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        all_rules = []
        for item in data.get("rules", []):
            is_exclude = item.get("exclude", False)
            rule = JournalRule(
                name=item["name"],
                keywords=item.get("keywords", []),
                amount_min=item.get("amount_min"),
                amount_max=item.get("amount_max"),
                transaction_type=item.get("transaction_type"),
                debit_account=item.get("debit_account", ""),
                credit_account=item.get("credit_account", ""),
                tax=item.get("tax", "課税仕入10%"),
                memo_template=item.get("memo_template", "{description}"),
                partner=item.get("partner"),
                priority=item.get("priority", 0),
                exclude=is_exclude,
                exclude_reason=item.get("exclude_reason", item["name"]),
            )
            all_rules.append(rule)

        # 優先度の高い順にソート
        all_rules.sort(key=lambda r: r.priority, reverse=True)

        self.exclusions = [r for r in all_rules if r.exclude]
        self.rules      = [r for r in all_rules if not r.exclude]

        total = len(all_rules)
        print(f"[RuleEngine] {len(self.rules)} 件のルール / "
              f"{len(self.exclusions)} 件の除外ルールを読み込みました")

    def is_excluded(self, item: dict) -> JournalRule | None:
        """
        除外ルールにマッチするか判定。
        マッチした場合は除外ルールを返す（手動確認対象）。
        """
        description = item.get("description", "") or ""
        amount = item.get("amount", 0) or 0
        for rule in self.exclusions:
            if not self._match_keywords(description, rule.keywords):
                continue
            if not self._match_amount(amount, rule):
                continue
            if not self._match_type(amount, rule.transaction_type):
                continue
            return rule
        return None

    def match(self, item: dict) -> JournalRule | None:
        """
        取引明細にマッチするルールを返す（最初にマッチしたもの）
        item: APIから取得した取引明細dict
          - "description": 摘要
          - "amount": 金額（正=収入, 負=支出）
        """
        description = item.get("description", "") or ""
        amount = item.get("amount", 0) or 0

        for rule in self.rules:
            if not self._match_keywords(description, rule.keywords):
                continue
            if not self._match_amount(amount, rule):
                continue
            if not self._match_type(amount, rule.transaction_type):
                continue
            return rule

        return None  # マッチなし → Claude APIフォールバックまたは手動仕訳

    def _match_keywords(self, description: str, keywords: list[str]) -> bool:
        if not keywords:
            return True
        desc_norm = _normalize(description)
        return any(_normalize(kw) in desc_norm for kw in keywords)

    def _match_amount(self, amount: int, rule: JournalRule) -> bool:
        abs_amount = abs(amount)
        if rule.amount_min is not None and abs_amount < rule.amount_min:
            return False
        if rule.amount_max is not None and abs_amount > rule.amount_max:
            return False
        return True

    def _match_type(self, amount: int, transaction_type: str | None) -> bool:
        if transaction_type is None:
            return True
        if transaction_type == "expense":
            return amount < 0
        if transaction_type == "income":
            return amount > 0
        return True

    def build_memo(self, rule: JournalRule, item: dict) -> str:
        """摘要テンプレートに実際の値を埋め込む"""
        return rule.memo_template.format(
            description=item.get("description", ""),
            amount=abs(item.get("amount", 0)),
            date=item.get("recognized_at", ""),
        )

    def unmatched_summary(self, items: list[dict]) -> list[dict]:
        """マッチしなかった取引明細の一覧を返す"""
        return [item for item in items if self.match(item) is None]
