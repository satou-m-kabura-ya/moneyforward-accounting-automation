"""
マネーフォワード クラウド会計 自動仕訳スクリプト

使い方:
  python main.py                    # 全口座を自動処理（Web連携 + CSV）
  python main.py --dry-run          # ドライラン（登録せず確認のみ）
  python main.py --web-only         # 自動連携口座（GMO・住信SBI・MFカード）のみ
  python main.py --csv-only         # CSVインポート口座のみ
  python main.py --list-accounts    # 連携口座IDの一覧表示
  python main.py --list-master      # 勘定科目・税区分の一覧表示
  python main.py --discover-api     # 登録APIエンドポイントを特定（初回のみ）
  python main.py --headless false   # ブラウザを表示して実行（デバッグ用）

処理フロー（Webモード）:
  1. Playwrightでマネーフォワード クラウド会計にログイン
  2. /api/v1/account_transactions/journalizing_suggestions から未入力明細を全件取得
  3. config/rules.yaml のルールで勘定科目を判定
  4. 内部APIで仕訳を登録（入力済みに変更）
  5. 未マッチは data/unmatched.csv に出力

処理フロー（CSVモード）:
  1. data/csv/ フォルダの銀行・カードCSVを読み込む
  2. config/rules.yaml のルールで勘定科目を判定
  3. POST /api/v3/journals で仕訳を登録
"""

import argparse
import csv
import os
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "src"))

from auth import MFAuth
from api_client import MFAccountingClient
from rule_engine import RuleEngine


# ─────────────────────────────────────────
# 設定読み込み
# ─────────────────────────────────────────

def load_settings() -> dict:
    with open(ROOT / "config" / "settings.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_login_credentials(settings: dict) -> tuple[str, str]:
    """環境変数 → settings.yaml の順でログイン情報を取得"""
    email = os.environ.get("MF_EMAIL") or settings.get("web_login", {}).get("email", "")
    password = os.environ.get("MF_PASSWORD") or settings.get("web_login", {}).get("password", "")
    if not email or email == "YOUR_EMAIL@example.com":
        print("[ERROR] config/settings.yaml の web_login.email を設定してください。")
        print("        または環境変数 MF_EMAIL / MF_PASSWORD を設定してください。")
        sys.exit(1)
    return email, password


# ─────────────────────────────────────────
# マスタ表示
# ─────────────────────────────────────────

def list_accounts(client: MFAccountingClient):
    """連携口座の一覧を表示"""
    print("\n--- 連携口座（銀行・カード）一覧 ---")
    raw = client._get("/api/v3/connected_accounts")
    accounts = raw.get("connected_accounts", [])
    if not accounts:
        print("  （連携口座が見つかりません）")
        return
    for acc in accounts:
        print(f"  ID  : {acc['id']}")
        print(f"  名前: {acc.get('name', '')}\n")


def list_master(client: MFAccountingClient):
    """勘定科目・税区分の一覧を表示"""
    print("\n--- 勘定科目一覧 ---")
    for acc in client.get_accounts():
        print(f"  {acc.get('name', ''):20s}  ID: {acc['id']}")
    print("\n--- 税区分一覧 ---")
    for tax in client.get_taxes():
        print(f"  {tax.get('name', ''):30s}  ID: {tax['id']}")


# ─────────────────────────────────────────
# CSVモード（取引明細_熊木 / 取引明細_佐藤）
# ─────────────────────────────────────────

def read_csv_transactions(csv_path: Path, account_cfg: dict) -> list[dict]:
    enc = account_cfg.get("encoding", "utf-8-sig")
    date_col = account_cfg.get("date_col", "日付")
    content_col = account_cfg.get("content_col", "摘要")
    expense_col = account_cfg.get("expense_col", "出金額")
    income_col = account_cfg.get("income_col", "入金額")

    transactions = []
    try:
        with open(csv_path, encoding=enc, errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                tx_date = row.get(date_col, "").strip()
                content = row.get(content_col, "").strip()
                expense_str = (row.get(expense_col, "") or "").strip().replace(",", "").replace("¥", "") or "0"
                income_str = (row.get(income_col, "") or "").strip().replace(",", "").replace("¥", "") or "0"
                try:
                    expense = int(float(expense_str))
                except ValueError:
                    expense = 0
                try:
                    income = int(float(income_str))
                except ValueError:
                    income = 0
                if not tx_date or (expense == 0 and income == 0):
                    continue
                if expense > 0:
                    transactions.append({"date": tx_date, "value": expense, "side": "EXPENSE", "content": content})
                elif income > 0:
                    transactions.append({"date": tx_date, "value": income, "side": "INCOME", "content": content})
    except Exception as e:
        print(f"  [ERROR] CSV読み込み失敗 {csv_path.name}: {e}")
    return transactions


def build_journal_payload(rule, tx: dict, debit_id: str, credit_id: str, tax_id: str, memo: str) -> dict:
    value = tx["value"]
    return {
        "journal": {
            "transaction_date": tx["date"],
            "journal_type": "journal_entry",
            "memo": memo,
            "branches": [{"debitor": {"value": value, "tax_id": tax_id, "account_id": debit_id},
                          "creditor": {"value": value, "tax_id": tax_id, "account_id": credit_id}}],
        }
    }


def run_csv_mode(settings: dict, client: MFAccountingClient, rule_engine: RuleEngine,
                 dry_run: bool, csv_dir: Path) -> tuple[int, int, list]:
    accounts = client.get_accounts()
    taxes = client.get_taxes()
    trade_partners = client.get_trade_partners()

    csv_accounts = [a for a in settings.get("accounts", []) if a.get("mode") == "csv" and a.get("enabled", True)]
    csv_files = sorted(csv_dir.glob("*.csv")) + sorted(csv_dir.glob("*.CSV"))
    if not csv_files:
        print(f"\n[INFO] {csv_dir} にCSVファイルが見つかりません。")
        return 0, 0, []

    total_created = total_skipped = 0
    all_unmatched = []

    for csv_path in csv_files:
        account_cfg = settings.get("default_csv_columns", {})
        for acc in csv_accounts:
            pattern = acc.get("csv_filename_pattern", "")
            if pattern and pattern.lower() in csv_path.name.lower():
                account_cfg = {**settings.get("default_csv_columns", {}), **acc}
                break

        print(f"\n{'='*55}\nCSV: {csv_path.name}\n{'='*55}")
        transactions = read_csv_transactions(csv_path, account_cfg)
        print(f"  取込件数: {len(transactions)} 件")

        for tx in transactions:
            item = {"description": tx["content"], "amount": -tx["value"] if tx["side"] == "EXPENSE" else tx["value"],
                    "recognized_at": tx["date"]}
            rule = rule_engine.match(item)
            if rule is None:
                print(f"  [未マッチ] {tx['date']} {tx['content']:30s} {tx['value']:>8,}円")
                all_unmatched.append(tx)
                total_skipped += 1
                continue

            debit_id = client.find_account_by_name(rule.debit_account, accounts)
            credit_id = client.find_account_by_name(rule.credit_account, accounts)
            tax_id = client.find_tax_by_name(rule.tax, taxes)

            if not debit_id or not credit_id or not tax_id:
                print(f"  [設定エラー] {tx['content']}: 勘定科目または税区分が見つかりません")
                all_unmatched.append(tx)
                total_skipped += 1
                continue

            memo = rule_engine.build_memo(rule, item)
            payload = build_journal_payload(rule, tx, debit_id, credit_id, tax_id, memo)
            print(f"  {'[DRY-RUN]' if dry_run else '[仕訳登録]'} {tx['date']} {tx['content']:30s} {tx['value']:>8,}円  → {rule.debit_account}/{rule.credit_account}")

            if not dry_run:
                try:
                    client.create_journal(payload)
                    total_created += 1
                except Exception as e:
                    print(f"    [ERROR] {e}")
                    all_unmatched.append(tx)
                    total_skipped += 1
            else:
                total_created += 1

    return total_created, total_skipped, all_unmatched


# ─────────────────────────────────────────
# Webモード（GMO・住信SBI・MFカード）
# ─────────────────────────────────────────

def run_web_mode(settings: dict, rule_engine: RuleEngine, dry_run: bool,
                 headless: bool = True,
                 api_client: "MFAccountingClient | None" = None) -> tuple[int, int, list]:
    """Playwrightでウェブ画面から未入力明細を取得して仕訳登録"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[ERROR] Playwrightがインストールされていません。")
        print("  python -m pip install playwright && python -m playwright install chromium")
        sys.exit(1)

    email, password = get_login_credentials(settings)
    web_accounts = [a for a in settings.get("accounts", []) if a.get("mode") == "web" and a.get("enabled", True)]

    total_created = total_skipped = 0
    all_unmatched = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        session_file = ROOT / "data" / "session.json"
        context = browser.new_context(
            storage_state=str(session_file) if session_file.exists() else None
        )
        page = context.new_page()

        # ─── ログイン（セッションが有効なら再利用、無効なら再ログイン） ───
        def _ensure_logged_in(force_relogin: bool = False):
            nonlocal context, page
            if force_relogin and session_file.exists():
                print("  セッションをクリアして再ログインします...")
                session_file.unlink()
                page.close()
                context.close()
                context2 = browser.new_context()  # セッションなし
                page2 = context2.new_page()
                # nonlocalで差し替え
                nonlocal_refs["context"] = context2
                nonlocal_refs["page"] = page2
            else:
                nonlocal_refs["context"] = context
                nonlocal_refs["page"] = page

            _page = nonlocal_refs["page"]
            # ルートURLからアクセス → MFが正しい会計期間コンテキストを確立
            _page.goto("https://accounting.moneyforward.com/", timeout=30000)
            _page.wait_for_load_state("networkidle", timeout=30000)
            pass  # ルートURL到達確認

            if "sign_in" in _page.url or "login" in _page.url or "id.moneyforward" in _page.url:
                _do_login(_page, email, password)
                session_file.parent.mkdir(parents=True, exist_ok=True)
                nonlocal_refs["context"].storage_state(path=str(session_file))
                print("  ✅ ログイン完了・セッション保存")
                pass

        nonlocal_refs: dict = {}
        _ensure_logged_in()
        context = nonlocal_refs["context"]
        page    = nonlocal_refs["page"]

        # ─── cti（会社テナントID）をURLから取得 ───
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(page.url)
        cti = parse_qs(parsed.query).get("cti", [None])[0]
        if cti:
            print(f"  会社コンテキスト取得: cti={cti}")
        else:
            print("  [WARNING] ctiが取得できませんでした。URLを確認してください。")

        # ─── マスタデータ（勘定科目・税区分）を取得 ───
        print("\n内部マスタデータを取得中...")
        time.sleep(2)  # JS描画待機

        internal_master = _fetch_internal_master(page)

        # 公開APIが利用可能な場合、勘定科目・税区分を上書き（より信頼性が高い）
        if api_client and not internal_master.get("accounts"):
            print("  公開APIから勘定科目・税区分を取得中...")
            try:
                from urllib.parse import unquote as _unquote

                def _decode_id(raw: str) -> str:
                    """公開APIのURLエンコードIDをデコードして内部形式に変換"""
                    return _unquote(raw)

                pub_accounts = api_client.get_accounts()
                pub_taxes    = api_client.get_taxes()
                for acc in pub_accounts:
                    name = acc.get("name", "")
                    iid  = _decode_id(acc.get("id", ""))
                    subs = acc.get("sub_account_items", [])
                    first_sub = _decode_id(subs[0].get("id", "")) if subs else ""
                    internal_master["accounts"][name] = {
                        "id": iid,
                        "default_sub_id": first_sub,
                        "sub_map": {s.get("name",""): _decode_id(s.get("id","")) for s in subs},
                    }
                for tax in pub_taxes:
                    internal_master["taxes"][tax.get("name", "")] = _decode_id(tax.get("id", ""))
                print(f"  勘定科目: {len(internal_master['accounts'])} 件 / "
                      f"税区分: {len(internal_master['taxes'])} 件（公開APIより取得）")
            except Exception as e:
                print(f"  [WARNING] 公開API取得失敗: {e}")

        # ─── 未入力明細を取得（cti付きURL、インターセプト優先） ───
        print("\n未入力明細を取得中...")
        try:
            all_transactions, master_overrides = _fetch_all_unprocessed(page, cti=cti)
        except _NeedsReloginError:
            print("  → セッションを破棄して再ログインします（2FAが必要な場合があります）...")
            _ensure_logged_in(force_relogin=True)
            context = nonlocal_refs["context"]
            page    = nonlocal_refs["page"]
            # 再ログイン後にctiを再取得
            from urllib.parse import urlparse, parse_qs
            parsed2 = urlparse(page.url)
            cti = parse_qs(parsed2.query).get("cti", [cti])[0]
            all_transactions, master_overrides = _fetch_all_unprocessed(page, cti=cti)
        print(f"  未入力明細: {len(all_transactions)} 件")

        # ページロード時に内部IDが取得できた場合は上書き（公開API IDより優先）
        if master_overrides.get("accounts"):
            internal_master["accounts"] = master_overrides["accounts"]
        if master_overrides.get("taxes"):
            internal_master["taxes"] = master_overrides["taxes"]

        # ─── 登録APIエンドポイントを特定 ───
        register_api = _load_register_api(settings)

        # ─── 口座フィルタ ───
        web_account_ids = {acc["account_id"] for acc in web_accounts}

        for tx in all_transactions:
            # ── 新APIレスポンス構造からデータ抽出 ──
            source    = tx.get("sourceTransaction", {})
            candidate = tx.get("defaultCandidate", {})

            tx_id      = source.get("id") or tx.get("id", "")
            account_id = (source.get("financialSubAccount", {}).get("financialAccountId")
                          or tx.get("account_id", ""))
            description = (source.get("remark") or tx.get("defaultRemark", "")
                           or tx.get("remark", ""))
            amount      = int(source.get("amountJpy") or tx.get("amount", 0) or 0)
            date        = (candidate.get("recognizedAt") or tx.get("recognized_at", ""))[:10]
            mechanism   = candidate.get("journalizingMechanism", {}).get("mechanismType", "")

            # 口座フィルタ（web_account_ids に含まれる口座のみ処理）
            if web_account_ids and account_id not in web_account_ids:
                continue

            item = {
                "description": description,
                "amount":      amount,
                "recognized_at": date,
                "type":        "income" if amount > 0 else "expense",
            }

            # ─ 除外チェック（最優先） ─
            excl = rule_engine.is_excluded(item)
            if excl is not None:
                print(f"  [除外] {date} {description[:30]:30s} {amount:>8,}円"
                      f"  ← {excl.exclude_reason}")
                all_unmatched.append({"description": description, "amount": amount,
                                      "date": date, "reason": excl.exclude_reason})
                total_skipped += 1
                continue

            rule = rule_engine.match(item)

            # ─ ケース1: YAMLルールがマッチ ─
            if rule is not None:
                print(f"  {'[DRY-RUN]' if dry_run else '[仕訳登録]'} "
                      f"{date} {description[:30]:30s} {amount:>8,}円  "
                      f"→ {rule.debit_account}/{rule.credit_account}  ({rule.name})")
                if not dry_run and register_api:
                    try:
                        _register_via_internal_api(
                            page, tx_id, amount, description, date,
                            rule, register_api, internal_master, cti
                        )
                        total_created += 1
                    except Exception as e:
                        print(f"    [ERROR] {e}")
                        all_unmatched.append({"description": description,
                                              "amount": amount, "date": date})
                        total_skipped += 1
                else:
                    total_created += 1
                continue

            # ─ ケース2: Claude APIフォールバック ─
            available_accounts = list((internal_master or {}).get("accounts", {}).keys())
            claude_rule = _ask_claude_for_account(
                description, amount, available_accounts, settings
            )
            if claude_rule and claude_rule.get("confidence") in ("high", "medium"):
                d_acc = claude_rule.get("debit_account", "")
                c_acc = claude_rule.get("credit_account", "")
                tax   = claude_rule.get("tax", "課税仕入10%")
                reason = claude_rule.get("reason", "")
                confidence = claude_rule.get("confidence", "")
                print(f"  {'[DRY-RUN]' if dry_run else '[Claude仕訳]'} "
                      f"{date} {description[:30]:30s} {amount:>8,}円  "
                      f"→ {d_acc}/{c_acc}  [Claude:{confidence}] {reason}")
                if not dry_run and register_api:
                    from src.rule_engine import JournalRule as _JR
                    tmp_rule = _JR(
                        name=f"Claude:{description[:15]}",
                        keywords=[], amount_min=None, amount_max=None,
                        transaction_type=None,
                        debit_account=d_acc, credit_account=c_acc,
                        tax=tax, memo_template="{description}",
                        partner=None, priority=0,
                    )
                    try:
                        _register_via_internal_api(
                            page, tx_id, amount, description, date,
                            tmp_rule, register_api, internal_master, cti
                        )
                        total_created += 1
                    except Exception as e:
                        print(f"    [ERROR] {e}")
                        all_unmatched.append({"description": description,
                                              "amount": amount, "date": date})
                        total_skipped += 1
                else:
                    total_created += 1
                continue

            # ─ ケース3: 未マッチ（Claude APIもlow/失敗） ─
            if claude_rule:
                reason_txt = claude_rule.get("reason", "")
                print(f"  [未マッチ] {date} {description[:30]:30s} {amount:>8,}円"
                      f"  ← Claude判断困難: {reason_txt}")
            else:
                print(f"  [未マッチ] {date} {description[:30]:30s} {amount:>8,}円")
            all_unmatched.append({"description": description, "amount": amount, "date": date})
            total_skipped += 1

        browser.close()

    return total_created, total_skipped, all_unmatched


def _ask_claude_for_account(
    description: str, amount: int, available_accounts: list[str], settings: dict
) -> dict | None:
    """
    Claude APIを使って勘定科目を自動判定する（Stage2フォールバック）。
    戻り値: {"debit_account", "credit_account", "tax", "confidence", "reason"}
            confidence: "high" / "medium" / "low"
            low または失敗時は None を返す
    """
    try:
        import anthropic, json as _j
    except ImportError:
        return None

    # 使用可能な支出科目と収入科目を分類
    EXPENSE_ACCOUNTS = [
        "旅費交通費", "通信費", "消耗品費", "新聞図書費", "広告宣伝費",
        "会議費", "接待交際費", "地代家賃", "水道光熱費", "支払手数料",
        "給料手当", "法定福利費", "外注費", "租税公課", "修繕費",
        "保険料", "リース料", "雑費", "未払金",
    ]
    INCOME_ACCOUNTS = ["売掛金", "売上高", "受取利息", "雑収入", "普通預金"]
    CREDIT_FOR_EXPENSE = "普通預金"   # 支出の貸方
    DEBIT_FOR_INCOME   = "普通預金"   # 収入の借方

    tx_type = "支出" if amount < 0 else "収入"
    abs_amt = abs(amount)

    # available_accounts が空の場合はデフォルトリストを使用
    accs = available_accounts if available_accounts else EXPENSE_ACCOUNTS

    prompt = f"""以下の銀行取引の勘定科目を判定してください。

取引情報:
- 摘要: {description}
- 金額: {abs_amt:,}円（{tx_type}）

使用可能な勘定科目:
{chr(10).join(f'- {a}' for a in EXPENSE_ACCOUNTS if a in accs or not accs)}

以下のJSON形式のみで回答してください（説明文不要）:
{{
  "debit_account": "借方勘定科目名",
  "credit_account": "貸方勘定科目名",
  "tax": "課税仕入10%",
  "confidence": "high",
  "reason": "判定理由（15文字以内）"
}}

判定基準:
- confidence: high=確実, medium=おそらく正しい, low=判断困難
- 支出の場合: credit_account は必ず「普通預金」
- 収入の場合: debit_account は必ず「普通預金」
- 税区分: 課税仕入10% / 不課税 / 非課税 / 課税売上10% のいずれか"""

    try:
        client = anthropic.Anthropic()
        response = client.messages.create(
            model="claude-haiku-4-5",   # コスト優先でHaikuを使用
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        # JSON部分を抽出
        start = text.find("{")
        end   = text.rfind("}") + 1
        if start < 0 or end <= start:
            return None
        result = _j.loads(text[start:end])
        if result.get("confidence") == "low":
            return result  # lowは呼び出し元でスキップ
        return result
    except Exception as e:
        return None


def _save_screenshot(page, name: str):
    """デバッグ用スクリーンショットを保存"""
    path = str(ROOT / "data" / f"{name}.png")
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    page.screenshot(path=path)
    print(f"  📸 スクリーンショット保存: data/{name}.png  (URL: {page.url})")


def _do_login(page, email: str, password: str):
    """
    MoneyForward ID の2ステップログインを実行する。
    ステップ1: メールアドレス入力 → Enter
    ステップ2: パスワード入力 → Enter
    ステップ3: 追加認証（2FA）が表示された場合 → ユーザーにコード入力を促す
    """
    print("ログイン中...")
    _save_screenshot(page, "login_01_start")

    # ── ステップ0: アカウント選択画面（以前ログインしたアカウント一覧）──
    if "account_selector" in page.url:
        try:
            account_link = page.get_by_text(email, exact=False).first
            account_link.wait_for(state="visible", timeout=5000)
            account_link.click()
            page.wait_for_load_state("networkidle", timeout=20000)
            _save_screenshot(page, "login_00_account_selected")
        except Exception:
            _save_screenshot(page, "login_error_account_selector")
            raise RuntimeError(
                f"アカウント選択画面で '{email}' のリンクが見つかりません。URL: {page.url}"
            )

        # 信頼済みデバイス等でパスワード再入力なしに直接ログイン後ホームへ
        # 遷移するケースがあるため、到達済みなら以降のステップを全てスキップ
        from urllib.parse import urlparse as _urlparse0
        if _urlparse0(page.url).hostname == "accounting.moneyforward.com":
            _save_screenshot(page, "login_06_success")
            print("ログイン成功！（アカウント選択のみで完了）")
            return

    # ── ステップ1: メールアドレス ──
    # アカウント選択画面経由の場合、既に sign_in/password に遷移しておりメール欄は
    # readonly で入力済みのため、このステップ自体をスキップする。
    if "sign_in/password" not in page.url:
        try:
            page.wait_for_selector(
                'input[type="email"]:not([readonly]), input[name="mf_user[email]"], #email',
                timeout=15000
            )
        except Exception:
            _save_screenshot(page, "login_error_no_email_field")
            raise RuntimeError(f"メール入力欄が見つかりません。URL: {page.url}")

        email_input = page.locator('input[type="email"]:not([readonly])').first
        email_input.wait_for(state="visible", timeout=15000)
        email_input.click()
        email_input.fill(email)
        _save_screenshot(page, "login_02_email_filled")

        email_input.press("Enter")
        page.wait_for_timeout(1000)
        page.wait_for_load_state("networkidle", timeout=20000)
        _save_screenshot(page, "login_03_after_next")

    # ── ステップ2: パスワードページ ──
    try:
        page.locator('input[type="password"]').first.wait_for(state="visible", timeout=10000)
        pw_input = page.locator('input[type="password"]').first
        pw_input.click()
        pw_input.fill(password)
        _save_screenshot(page, "login_04_password_filled")

        pw_input.press("Enter")
        page.wait_for_timeout(2000)
        page.wait_for_load_state("networkidle", timeout=20000)
        _save_screenshot(page, "login_05_after_password")

    except Exception:
        _save_screenshot(page, "login_03b_no_password_page")

    # ── ステップ3: 追加認証（2FA）対応 ──
    # 2FAページ検出: 認証コード入力欄 or "追加認証" テキストで判定
    if _is_2fa_page(page):
        print("\n" + "="*55)
        print("【追加認証が必要です】")
        print(f"  {email} にメールで認証コード（6桁）が送信されました。")
        print("  メールを確認して認証コードを入力してください。")
        print("="*55)
        _save_screenshot(page, "login_2fa_required")

        code = input("  認証コード（6桁）を入力してEnter: ").strip()
        if code:
            # email_otpページの認証コード入力欄を特定
            # placeholder="000000" の可視inputを使う（hidden inputを除外）
            code_input = page.locator('input[placeholder="000000"]').first
            if not code_input.count():
                # フォールバック: visible な text/number 入力欄
                code_input = page.locator('input[type="text"]:visible, input[type="number"]:visible').first
            if not code_input.count():
                # 最終フォールバック: visibleなinput全て
                code_input = page.locator('input:visible').first
            code_input.wait_for(state="visible", timeout=10000)
            code_input.click()
            code_input.fill(code)
            _save_screenshot(page, "login_2fa_code_filled")
            code_input.press("Enter")
            page.wait_for_timeout(2000)
            page.wait_for_load_state("networkidle", timeout=20000)
            _save_screenshot(page, "login_2fa_after_submit")

    # ── 最終確認: accounting.moneyforward.com に到達しているか ──
    # ホスト名で判定する（redirect_uri等のクエリパラメータに文字列が
    # 混入していると単純な文字列containsでは誤判定するため）
    from urllib.parse import urlparse as _urlparse
    if _urlparse(page.url).hostname != "accounting.moneyforward.com":
        # まだリダイレクトされていない場合は待機
        try:
            page.wait_for_url("https://accounting.moneyforward.com/**", timeout=30000)
        except Exception:
            _save_screenshot(page, "login_error_redirect_failed")
            raise RuntimeError(
                f"ログインに失敗しました。\n"
                f"  現在のURL: {page.url}\n"
                f"  data/login_error_redirect_failed.png を確認してください。"
            )

    _save_screenshot(page, "login_06_success")
    print("ログイン成功！")


def _is_2fa_page(page) -> bool:
    """追加認証（2FA）ページかどうかを判定"""
    try:
        # URLに "two_factor" や "otp" が含まれる場合
        if any(kw in page.url for kw in ["two_factor", "otp", "mfa", "verify", "auth_code"]):
            return True
        # ページ内に "追加認証" または "認証コード" というテキストがある場合
        content = page.content()
        if "追加認証" in content or "認証コード" in content:
            return True
    except Exception:
        pass
    return False


class _NeedsReloginError(Exception):
    """MF会計セッションコンテキストがズレているため再ログインが必要"""
    pass


def _fetch_all_unprocessed(
    page, cti: str | None = None
) -> "tuple[list[dict], dict]":
    """
    MFのReactアプリが自動的に呼び出すjournalizing_suggestions APIを
    レスポンスインターセプトで取得する。
    cti（会社テナントID）をURLに付与することで正しい会計コンテキストを確立する。
    勘定科目・税区分の内部IDマッピングも同時にキャプチャして返す。
    Returns: (transactions, master_overrides)
    """
    all_items: list[dict] = []
    captured_responses: list[dict] = []
    has_messages_error = False
    # 勘定科目・税区分の内部IDマッピング
    captured_accounts: dict = {}
    captured_taxes: dict = {}

    import json as _json

    def _on_response(response):
        nonlocal has_messages_error
        url = response.url
        is_suggestions = "journalizing_suggestions" in url
        is_sync        = "journalizing_configurations/sync" in url
        is_accounts    = ("categorized_items" in url or "account_items" in url or
                          "ledger_accounts" in url)
        is_excises     = "excises" in url

        if not (is_suggestions or is_sync or is_accounts or is_excises):
            return
        try:
            raw  = response.body()
            data = _json.loads(raw)
        except Exception:
            return

        if isinstance(data, dict):
            if is_suggestions:
                if "messages" in data:
                    has_messages_error = True
                txs = data.get("data", data.get("account_transactions", []))
                if txs:
                    captured_responses.append({"account_transactions": txs, "_raw": data})
            if is_sync:
                pass  # sync完了
            # 勘定科目マッピングをキャプチャ
            if is_accounts and not captured_accounts:
                # categorized_items: {"data": [{"categoryName": "...", "items": [...]}]}
                raw_data = data.get("data", [])
                if isinstance(raw_data, list) and raw_data and isinstance(raw_data[0], dict) and "items" in raw_data[0]:
                    # nested categorized_items format
                    for cat in raw_data:
                        for item in (cat.get("items") or []):
                            label = item.get("label", "")
                            iid   = item.get("id", "")
                            if label and iid:
                                captured_accounts[label] = {"id": iid, "default_sub_id": "", "sub_map": {}}
                else:
                    # flat format
                    flat_items = (data.get("account_items") or data.get("accounts") or raw_data or [])
                    for item in flat_items:
                        if not isinstance(item, dict):
                            continue
                        name = item.get("label") or item.get("name", "")
                        iid  = item.get("id", "")
                        if name and iid:
                            captured_accounts[name] = {"id": iid, "default_sub_id": "", "sub_map": {}}
            # 税区分マッピングをキャプチャ (label フィールドを使用)
            if is_excises and not captured_taxes:
                items = data.get("data") or data.get("excises") or data.get("taxes") or []
                if isinstance(items, list) and items:
                    for item in items:
                        if isinstance(item, dict):
                            label = item.get("label") or item.get("name", "")
                            iid   = item.get("id", "")
                            if label and iid:
                                captured_taxes[label] = iid
        elif isinstance(data, list):
            if is_suggestions:
                captured_responses.append({"account_transactions": data})

    # cti付きURLでナビゲート → MFが正しい会計期間コンテキストを確立
    nav_url = "https://accounting.moneyforward.com/transaction_journals"
    if cti:
        nav_url += f"?cti={cti}"

    page.on("response", _on_response)
    try:
        page.goto(nav_url, timeout=30000, wait_until="networkidle")
        time.sleep(5)  # React初期化とAPI呼び出し完了を待機

        # ─── 「続きを表示」ボタンをクリックして全件読み込む ───
        # count()は即時DOMチェックのため未レンダリング時に取りこぼす。
        # wait_for_selectorで出現を待ってから判定する。
        more_btn_selector = 'button:has-text("続きを表示"), a:has-text("続きを表示")'
        max_clicks = 30  # 安全のための上限
        for _ in range(max_clicks):
            try:
                page.wait_for_selector(more_btn_selector, timeout=5000)
            except Exception:
                break  # ボタンが出現しなければ全件読み込み完了とみなす
            more_btn = page.locator(more_btn_selector).first
            try:
                more_btn.scroll_into_view_if_needed()
                more_btn.click()
                page.wait_for_load_state("networkidle", timeout=15000)
                time.sleep(2)  # 追加分のAPI呼び出し・再描画待機
            except Exception:
                break
    finally:
        page.remove_listener("response", _on_response)

    if has_messages_error and not captured_responses:
        raise _NeedsReloginError("セッションコンテキスト不整合（インターセプト時）")

    for data in captured_responses:
        items = data.get("account_transactions", [])
        all_items.extend(items)

    if all_items:
        print(f"  → {len(all_items)} 件の未処理明細を取得")
    else:
        print("  → インターセプトで 0 件（フォールバック: 手動fetch）")
        all_items = _fetch_unprocessed_manual(page, cti=cti)

    if captured_accounts:
        print(f"  → 勘定科目: {len(captured_accounts)} 件（内部APIより取得）")
    if captured_taxes:
        print(f"  → 税区分: {len(captured_taxes)} 件（内部APIより取得）")

    master_overrides = {}
    if captured_accounts:
        master_overrides["accounts"] = captured_accounts
    if captured_taxes:
        master_overrides["taxes"] = captured_taxes

    return all_items, master_overrides


def _fetch_unprocessed_manual(page, cti: str | None = None) -> list[dict]:
    """フォールバック: page.evaluate()でAPIを直接呼び出す"""
    all_items = []
    offset = 0
    per_page = 100

    while True:
        cti_param = f"&cti={cti}" if cti else ""
        url = (f"https://accounting.moneyforward.com/api/v1/account_transactions/"
               f"journalizing_suggestions?sort_by_recognized_at=asc"
               f"&per_page={per_page}&offset={offset}{cti_param}")
        result = page.evaluate(f"""
            (async () => {{
                const r = await fetch('{url}', {{
                    headers: {{'Accept': 'application/json',
                               'X-Requested-With': 'XMLHttpRequest'}}
                }});
                const text = await r.text();
                try {{ return JSON.parse(text); }} catch {{ return {{ _error: text.substring(0, 200) }}; }}
            }})()
        """)

        if isinstance(result, dict) and "_error" in result:
            print(f"  [WARNING] 明細APIエラー: {result['_error']}")
            break
        if isinstance(result, dict) and "messages" in result:
            print(f"  [WARNING] 明細API messages: {result['messages']}")
            break

        # data キーまたは account_transactions キーで取得
        items = []
        if isinstance(result, dict):
            items = result.get("data", result.get("account_transactions", []))
        elif isinstance(result, list):
            items = result
        if not items:
            break
        all_items.extend(items)
        if len(items) < per_page:
            break
        offset += per_page

    return all_items


def _parse_amount(tx: dict) -> int:
    """取引の金額を符号付きで返す（支出=負、収入=正）"""
    amount = tx.get("amount", 0) or 0
    return int(amount)


def _load_register_api(settings: dict) -> dict | None:
    """登録APIの設定を読み込む（data/register_api.json に保存）"""
    api_file = ROOT / "data" / "register_api.json"
    if api_file.exists():
        import json
        with open(api_file, encoding="utf-8") as f:
            return json.load(f)
    print("\n[WARNING] 登録APIエンドポイントが未特定です。")
    print("  --discover-api を実行して登録APIを特定してください。")
    print("  ドライランモードで続行します。")
    return None


def _fetch_internal_master(page) -> dict:
    """
    内部APIからマスタデータ（勘定科目・税区分・部門）を取得する。
    rules.yaml の勘定科目名 → 内部 ledgerAccountId のマッピングに使用。
    """
    master = {"accounts": {}, "taxes": {}, "department_id": "", "cti": ""}

    # cti をURLから取得（会社識別子）
    try:
        cti = page.evaluate(
            "new URL(window.location.href).searchParams.get('cti') || ''"
        )
        master["cti"] = cti
    except Exception:
        pass

    cti = master.get("cti", "")

    # 勘定科目 — /api/v1/categorized_items を使用
    # レスポンス: {"data": [{"categoryName": "...", "items": [{"id": "...", "label": "..."}]}]}
    try:
        result = page.evaluate("""
            (async () => {
                const r = await fetch('/api/v1/categorized_items', {
                    headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
                });
                if (!r.ok) return null;
                return await r.json();
            })()
        """)
        if isinstance(result, dict):
            categories = result.get("data", [])
            for cat in categories:
                for item in (cat.get("items") or []):
                    label = item.get("label", "")
                    iid   = item.get("id", "")
                    if label and iid:
                        master["accounts"][label] = {
                            "id": iid,
                            "default_sub_id": "",
                            "sub_map": {},
                        }
            if master["accounts"]:
                print(f"  勘定科目: {len(master['accounts'])} 件取得 (/api/v1/categorized_items)")
            else:
                print("  [WARNING] 勘定科目の取得に失敗しました。--list-master で公開APIを確認してください。")
        else:
            print("  [WARNING] 勘定科目の取得に失敗しました。--list-master で公開APIを確認してください。")
    except Exception as e:
        print(f"  [WARNING] 勘定科目取得エラー: {e}")

    # 税区分 — /api/v1/excises?is_active=true を使用
    # レスポンス: {"data": [{"id": "...", "label": "..."}]}
    try:
        result = page.evaluate("""
            (async () => {
                const r = await fetch('/api/v1/excises?is_active=true', {
                    headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}
                });
                if (!r.ok) return null;
                return await r.json();
            })()
        """)
        if isinstance(result, dict):
            items = result.get("data", [])
            for item in items:
                label = item.get("label", "")
                iid   = item.get("id", "")
                if label and iid:
                    master["taxes"][label] = iid
            if master["taxes"]:
                print(f"  税区分: {len(master['taxes'])} 件取得 (/api/v1/excises?is_active=true)")
            else:
                print("  [WARNING] 税区分の取得に失敗しました。")
        else:
            print("  [WARNING] 税区分の取得に失敗しました。")
    except Exception as e:
        print(f"  [WARNING] 税区分取得エラー: {e}")

    # 部門（departments）
    try:
        dept_ep = f"/api/v1/departments{('?cti=' + cti) if cti else ''}"
        result = page.evaluate(f"""
            (async () => {{
                const r = await fetch('{dept_ep}', {{
                    headers: {{'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest'}}
                }});
                return await r.json();
            }})()
        """)
        if isinstance(result, dict):
            depts = result.get("departments", [])
            if depts:
                master["department_id"] = depts[0].get("id", "")
    except Exception as e:
        print(f"  [WARNING] 部門の取得に失敗: {e}")

    return master


def _do_journalize_post(page, tx_id: str, payload: dict) -> dict:
    """POST /api/v1/account_transactions/{tx_id}/journalize を実行して結果を返す"""
    import json as _j
    url = (f"https://accounting.moneyforward.com"
           f"/api/v1/account_transactions/{tx_id}/journalize")
    csrf = page.evaluate(
        "document.querySelector('meta[name=\"csrf-token\"]')?.content || ''"
    )
    payload_json = _j.dumps(payload, ensure_ascii=False)
    result = page.evaluate(f"""
        (async () => {{
            const r = await fetch('{url}', {{
                method: 'POST',
                headers: {{
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'X-CSRF-Token': '{csrf}',
                    'X-Requested-With': 'XMLHttpRequest'
                }},
                body: {_j.dumps(payload_json)}
            }});
            const text = await r.text();
            let body;
            try {{ body = JSON.parse(text); }} catch {{ body = text.substring(0, 300); }}
            return {{ status: r.status, ok: r.ok, body: body }};
        }})()
    """)
    if not (isinstance(result, dict) and result.get("ok")):
        raise RuntimeError(
            f"登録失敗: status={result.get('status') if isinstance(result,dict) else result} "
            f"body={result.get('body') if isinstance(result,dict) else ''}"
        )
    return result


def _register_via_candidate(page, tx_id: str, candidate: dict, cti: str, source: dict):
    """MFのdefaultCandidateをそのままPOSTする（MFユーザールールのパススルー）"""
    branches = []
    for b in candidate.get("branches", []):
        d = b.get("debit", {})
        c = b.get("credit", {})
        branches.append({
            "debit": {
                "ledgerAccountId":    d.get("ledgerAccountId", ""),
                "ledgerSubAccountId": d.get("ledgerSubAccountId", ""),
                "departmentId":       d.get("departmentId", ""),
                "exciseId":           d.get("exciseId", ""),
                "tradePartnerId":     d.get("tradePartnerId", ""),
                "totalValue":         d.get("totalValue", 0),
                "invoiceKindName":    d.get("invoiceKindName", "not_target"),
            },
            "credit": {
                "ledgerAccountId":    c.get("ledgerAccountId", ""),
                "ledgerSubAccountId": c.get("ledgerSubAccountId", ""),
                "departmentId":       c.get("departmentId", ""),
                "exciseId":           c.get("exciseId", ""),
                "tradePartnerId":     c.get("tradePartnerId", ""),
                "invoiceKindName":    c.get("invoiceKindName", "not_target"),
                "totalValue":         c.get("totalValue", 0),
            },
            "remark": b.get("remark", source.get("remark", "")),
        })
    mech = candidate.get("journalizingMechanism", {})
    payload = {
        "cti":              cti,
        "recognizedAt":     candidate.get("recognizedAt", ""),
        "memo":             candidate.get("memo", ""),
        "saveAsRule":       False,
        "tagNames":         candidate.get("tagNames", []),
        "coffretFileUuids": [],
        "branches":         branches,
    }
    if mech.get("journalTemplateId"):
        payload["journalTemplateId"] = mech["journalTemplateId"]
    _do_journalize_post(page, tx_id, payload)


def _register_via_internal_api(
    page, tx_id: str, amount: int, description: str, date: str,
    rule, register_api: dict, internal_master: dict | None = None,
    cti: str = ""
):
    """
    YAMLルールに基づいて仕訳を登録する。
    エンドポイント: POST /api/v1/account_transactions/{tx_id}/journalize
    """
    accounts = (internal_master or {}).get("accounts", {})
    taxes    = (internal_master or {}).get("taxes", {})
    dept_id  = (internal_master or {}).get("department_id", "")

    # テンプレートから departmentId を補完
    if not dept_id:
        template = register_api.get("payload_template", {})
        branches = template.get("branches", [{}])
        dept_id = (branches[0].get("debit", {}) if branches else {}).get("departmentId", "")

    # rules.yaml の税区分名 → MF内部ラベルのエイリアスマップ
    _TAX_ALIASES: dict[str, str] = {
        "課税仕入10%":  "課仕 10%",
        "課税仕入8%":   "課仕 8%",
        "課税仕入8%(軽)": "課仕 (軽)8%",
        "課税売上10%":  "課売 10%",
        "課税売上8%":   "課売 8%",
        "不課税":       "対象外",
        "非課税":       "非仕",   # 費用側デフォルト
        "非課税売上":   "非売",
        "対象外":       "対象外",
    }

    debit_info  = accounts.get(rule.debit_account, {})
    credit_info = accounts.get(rule.credit_account, {})
    debit_id    = debit_info.get("id", "")
    credit_id   = credit_info.get("id", "")
    debit_sub   = debit_info.get("default_sub_id", "")
    credit_sub  = credit_info.get("default_sub_id", "")
    # 直接マッチ → エイリアス → デフォルト(対象外) の順に試す
    tax_name = rule.tax or ""
    tax_id   = taxes.get(tax_name) or taxes.get(_TAX_ALIASES.get(tax_name, ""), "")

    if not debit_id or not credit_id:
        raise RuntimeError(
            f"勘定科目IDが見つかりません: "
            f"借方='{rule.debit_account}'({debit_id}), 貸方='{rule.credit_account}'({credit_id})\n"
            f"  利用可能: {list(accounts.keys())[:10]}..."
        )

    abs_amount = abs(amount)
    # 空文字列はNoneに変換（APIはnullを受け入れるが""を拒否する）
    def _or_none(v: str) -> str | None:
        return v if v else None

    # 課税側と非課税側の exciseId を分離する
    # 仕訳の原則: 課税は「実態側」(費用→debit/収益→credit) に付与し、
    #            「決済側」(支払→credit/入金→debit) は 対象外 を使う
    _raw_tax    = (rule.tax or "")
    _mf_tax     = _TAX_ALIASES.get(_raw_tax, _raw_tax)
    non_tax_id  = taxes.get("対象外", "")           # 対象外 = 決済側デフォルト
    is_income   = getattr(rule, "transaction_type", "") == "income"

    if is_income:
        # 収益側 = credit に税を付与、debit（入金）は対象外
        debit_excise  = non_tax_id
        credit_excise = tax_id
    else:
        # 費用側 = debit に税を付与、credit（支払）は対象外
        debit_excise  = tax_id
        credit_excise = non_tax_id

    # invoiceKindName: 課税仕入 → debit=qualified/credit=not_target
    #                  課税売上 → debit=not_target/credit=qualified
    #                  その他  → not_target
    if "課仕" in _mf_tax or "仕入" in _raw_tax:
        debit_invoice, credit_invoice = "qualified", "not_target"
    elif "課売" in _mf_tax or "売上" in _raw_tax:
        debit_invoice, credit_invoice = "not_target", "qualified"
    else:
        debit_invoice, credit_invoice = "not_target", "not_target"

    payload = {
        "cti":              cti,
        "recognizedAt":     date,
        "memo":             "",
        "saveAsRule":       False,
        "tagNames":         [],
        "coffretFileUuids": [],
        "branches": [{
            "debit": {
                "ledgerAccountId":    debit_id,
                "ledgerSubAccountId": _or_none(debit_sub),
                "departmentId":       _or_none(dept_id),
                "exciseId":           _or_none(debit_excise),
                "tradePartnerId":     None,
                "totalValue":         abs_amount,
                "invoiceKindName":    debit_invoice,
            },
            "credit": {
                "ledgerAccountId":    credit_id,
                "ledgerSubAccountId": _or_none(credit_sub),
                "departmentId":       _or_none(dept_id),
                "exciseId":           _or_none(credit_excise),
                "tradePartnerId":     None,
                "invoiceKindName":    credit_invoice,
                "totalValue":         abs_amount,
            },
            "remark": description,
        }],
    }
    _do_journalize_post(page, tx_id, payload)


def discover_register_api(settings: dict, headless: bool = False):
    """
    「登録」ボタン押下のAPIをキャプチャして data/register_api.json に保存。
    注意: テスト用の未入力明細で1件実際に登録されます。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("[ERROR] playwright をインストールしてください。")
        sys.exit(1)

    import json as json_module
    email, password = get_login_credentials(settings)
    captured = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        session_file = ROOT / "data" / "session.json"
        context = browser.new_context(
            storage_state=str(session_file) if session_file.exists() else None
        )
        page = context.new_page()

        # リクエストを傍受
        def on_request(req):
            if "/api/v1/" in req.url and req.method in ("POST", "PUT", "PATCH"):
                skip = ["journalizing_configurations/sync", "analytics", "google"]
                if not any(s in req.url for s in skip):
                    captured["url"] = req.url
                    captured["method"] = req.method
                    try:
                        captured["payload"] = json_module.loads(req.post_data or "{}")
                    except Exception:
                        captured["payload"] = {}
                    print(f"\n[CAPTURED] {req.method} {req.url}")

        page.on("request", on_request)

        # ─── ログイン ───
        page.goto("https://accounting.moneyforward.com/transaction_journals", timeout=30000)
        page.wait_for_load_state("networkidle", timeout=20000)

        if "id.moneyforward" in page.url or "sign_in" in page.url or "login" in page.url:
            _do_login(page, email, password)
            session_file.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(session_file))
            page.goto("https://accounting.moneyforward.com/transaction_journals", timeout=30000)
            page.wait_for_load_state("networkidle", timeout=20000)

        # ─── React描画を待つ ───
        print("ページのReactコンポーネント描画待機中...")
        try:
            # 「登録」ボタンが現れるまで最大30秒待機
            page.wait_for_selector('button:has-text("登録")', timeout=30000)
        except Exception:
            # 見つからない場合はスクリーンショットを保存してデバッグ
            screenshot_path = str(ROOT / "data" / "debug_screenshot.png")
            page.screenshot(path=screenshot_path)
            print(f"[ERROR] 登録ボタンが見つかりません。")
            print(f"  スクリーンショット保存: {screenshot_path}")
            print(f"  現在のURL: {page.url}")
            print(f"  ページタイトル: {page.title()}")
            browser.close()
            return

        print("\n「登録」ボタンをクリックしてAPIを特定します...")
        # 「登録」ボタン（「一括登録」は除外）を特定してクリック
        register_btn = page.locator('button:has-text("登録"):not(:has-text("一括"))').first
        register_btn.scroll_into_view_if_needed()
        register_btn.click()
        page.wait_for_timeout(5000)
        browser.close()

    if captured:
        api_file = ROOT / "data" / "register_api.json"
        api_file.parent.mkdir(parents=True, exist_ok=True)
        save_data = {
            "url": captured.get("url"),
            "method": captured.get("method"),
            "payload_template": captured.get("payload", {}),
        }
        with open(api_file, "w", encoding="utf-8") as f:
            json_module.dump(save_data, f, ensure_ascii=False, indent=2)
        print(f"\n登録APIを特定しました！")
        print(f"  エンドポイント: {captured.get('method')} {captured.get('url')}")
        print(f"  保存先: {api_file}")
    else:
        print("[ERROR] APIがキャプチャできませんでした。ブラウザで手動確認してください。")


# ─────────────────────────────────────────
# サマリー出力
# ─────────────────────────────────────────

def print_summary(total_created: int, total_skipped: int, all_unmatched: list,
                  settings: dict, dry_run: bool):
    print(f"\n{'='*55}")
    print("処理結果サマリー")
    print(f"{'='*55}")
    print(f"  仕訳登録  : {total_created:4d} 件{'（ドライラン）' if dry_run else ''}")
    print(f"  未マッチ  : {total_skipped:4d} 件  ← 手動確認が必要")

    if all_unmatched:
        report_path = ROOT / settings.get("unmatched_report", "data/unmatched.csv")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", newline="", encoding="utf-8-sig") as f:
            fieldnames = list({k for row in all_unmatched for k in row.keys()})
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(all_unmatched)
        print(f"\n未マッチ明細 → {report_path}")
        print("config/rules.yaml にキーワードを追加して再実行してください。")


# ─────────────────────────────────────────
# メインエントリポイント
# ─────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="マネーフォワード クラウド会計 自動仕訳ツール")
    parser.add_argument("--dry-run", action="store_true", help="仕訳を登録せず確認のみ")
    parser.add_argument("--web-only", action="store_true", help="自動連携口座のみ処理（Playwrightモード）")
    parser.add_argument("--csv-only", action="store_true", help="CSVインポート口座のみ処理")
    parser.add_argument("--list-accounts", action="store_true", help="連携口座IDの一覧を表示")
    parser.add_argument("--list-master", action="store_true", help="勘定科目・税区分の一覧を表示")
    parser.add_argument("--discover-api", action="store_true", help="登録APIエンドポイントを特定（初回のみ）")
    parser.add_argument("--csv-dir", default="data/csv", help="CSVフォルダ（デフォルト: data/csv）")
    parser.add_argument("--headless", default="true", help="ブラウザをヘッドレスで実行（true/false）")
    args = parser.parse_args()

    settings = load_settings()
    headless = args.headless.lower() != "false"
    dry_run = args.dry_run or settings.get("dry_run", False)

    # ─ APIクライアント初期化（CSV/マスタ表示用）─
    auth = MFAuth(
        client_id=settings["api"]["client_id"],
        client_secret=settings["api"]["client_secret"],
    )
    token = auth.get_access_token()
    client = MFAccountingClient(token)

    if args.list_accounts:
        list_accounts(client)
        return

    if args.list_master:
        list_master(client)
        return

    if args.discover_api:
        discover_register_api(settings, headless=False)
        return

    if dry_run:
        print("\n*** ドライランモード（仕訳は登録されません） ***")

    rule_engine = RuleEngine(ROOT / "config" / "rules.yaml")
    total_created = total_skipped = 0
    all_unmatched = []

    # ─ Webモード ─
    if not args.csv_only:
        print("\n【Webモード】自動連携口座の未入力明細を処理中...")
        w_created, w_skipped, w_unmatched = run_web_mode(
            settings, rule_engine, dry_run, headless, api_client=client
        )
        total_created += w_created
        total_skipped += w_skipped
        all_unmatched.extend(w_unmatched)

    # ─ CSVモード ─
    if not args.web_only:
        csv_dir = ROOT / args.csv_dir
        csv_dir.mkdir(parents=True, exist_ok=True)
        csv_accounts = [a for a in settings.get("accounts", []) if a.get("mode") == "csv"]
        if csv_accounts:
            print("\n【CSVモード】CSVインポート口座を処理中...")
            c_created, c_skipped, c_unmatched = run_csv_mode(
                settings, client, rule_engine, dry_run, csv_dir
            )
            total_created += c_created
            total_skipped += c_skipped
            all_unmatched.extend(c_unmatched)

    print_summary(total_created, total_skipped, all_unmatched, settings, dry_run)


if __name__ == "__main__":
    main()
