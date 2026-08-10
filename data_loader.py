"""スプレッドシート取得・前処理。

対象は LU / N2 の 2 シート。それぞれに
- 「応対記録」タブ（1行1応対の生データ）
- 「YYYY年M月」タブ（日次の 応答率・完了率などの集計、月ごとに追加される）
がある。タブ一覧は `/pubhtml` を parse して自動発見するので、
月次タブが増えても設定変更は不要。

すべての取得は `st.cache_data(ttl=600)` で 10 分キャッシュ。
サイドバーの「最新に更新」ボタンから `st.cache_data.clear()` で強制リロードできる。
"""

from __future__ import annotations

import io
import re
import unicodedata
import urllib.request
from typing import Optional

import pandas as pd
import streamlit as st

# ─────────────────────────────────────────────
# シート定義
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# シート定義（デフォルトは hajuCS。他ブランドは Streamlit Cloud の Secrets で上書き）
# ─────────────────────────────────────────────

_DEFAULT_SHEETS: dict[str, str] = {
    "LU": (
        "https://docs.google.com/spreadsheets/d/e/"
        "2PACX-1vTWiegDekNpBX51UlMNzcfdDolAalIj1vFFm5CZvsazIVIdqxyFYGxf2RjXuo_4y0lN4fjpzIyU7y8M"
    ),
    "N2": (
        "https://docs.google.com/spreadsheets/d/e/"
        "2PACX-1vThXucwZtFi5pgYC0IODHVjgIAXJYy8Ntcip7YAqXOv5jmsEhmY02yD9YGWcs58qrRnpabFtpDbjOOx"
    ),
}

DEFAULT_BRAND_NAME = "hajuCS"


def _load_sheets_from_secrets() -> "dict[str, str]":
    """`st.secrets["sheets"]` からシート URL を読む。無ければデフォルトを返す。

    Secrets の書式例:
        [sheets]
        LU = "https://docs.google.com/spreadsheets/d/e/xxxxx"
        N2 = "https://docs.google.com/spreadsheets/d/e/yyyyy"

    Streamlit のバージョンにより `st.secrets` の挙動が異なるため、
    どの例外が飛んでも安全にデフォルトへフォールバックする。
    """
    default = dict(_DEFAULT_SHEETS)
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return default
        try:
            cfg = secrets_obj["sheets"]
        except Exception:
            return default
        if not cfg:
            return default
        result: dict[str, str] = {}
        try:
            for k, v in cfg.items():
                if v:
                    result[str(k)] = str(v)
        except Exception:
            return default
        return result if result else default
    except BaseException:
        return default


def load_brand_name() -> str:
    """`st.secrets["brand"]["name"]` からブランド名を読む。無ければデフォルト。"""
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return DEFAULT_BRAND_NAME
        try:
            name = secrets_obj["brand"]["name"]
        except Exception:
            return DEFAULT_BRAND_NAME
        return str(name) if name else DEFAULT_BRAND_NAME
    except BaseException:
        return DEFAULT_BRAND_NAME


def load_shared_config() -> "dict[str, str]":
    """全ブランド共通の埋め込みリソース設定を Secrets から読む。

    Secrets 例::

        [shared]
        line_management_url = "https://docs.google.com/spreadsheets/d/e/xxx/pubhtml"

    - `line_management_url`: 回線管理表（Google Sheets）の pubhtml URL。
      指定されていればダッシュボード上部に iframe で埋め込む。
    """
    empty: dict[str, str] = {}
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return empty
        try:
            raw = secrets_obj["shared"]
        except Exception:
            return empty
        if not raw:
            return empty
        result: dict[str, str] = {}
        try:
            for k, v in dict(raw).items():
                if v:
                    result[str(k)] = str(v)
        except Exception:
            return empty
        return result
    except BaseException:
        return empty


def load_brands_config() -> "dict[str, dict]":
    """マルチブランド構成を読む。`[brands.<key>]` セクション群を辞書化。

    Secrets の書式例::

        [brands.haju]
        display_name = "hajuCS"
        theme = "gold"
        # special_course は省略可（データから自動検出）

        [brands.haju.sheets]
        LU = "https://..."
        N2 = "https://..."

        [brands.coheart]
        display_name = "Co-HeartCS"
        theme = "green"
        special_course = "すまいる応援コース"

        [brands.coheart.sheets]
        LU = "..."
        N2 = "..."

    戻り値: {brand_key: {display_name, theme, special_course, sheets: {LU, N2, ...}}}
    `[brands]` が無ければ空辞書（従来の単一ブランドモード）。
    """
    empty: dict[str, dict] = {}
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return empty
        try:
            raw = secrets_obj["brands"]
        except Exception:
            return empty
        if not raw:
            return empty
        result: dict[str, dict] = {}
        try:
            for key, cfg in dict(raw).items():
                d = dict(cfg)
                sheets_raw = d.get("sheets", {})
                sheets = {}
                try:
                    for k, v in dict(sheets_raw).items():
                        if v:
                            sheets[str(k)] = str(v)
                except Exception:
                    sheets = {}
                sc = d.get("special_course")
                survey = d.get("survey_url")
                result[str(key)] = {
                    "display_name": str(d.get("display_name", key)),
                    "theme": str(d.get("theme", "gold")),
                    "special_course": str(sc) if sc else None,
                    "sheets": sheets,
                    # 任意: ブランド別アンケートシート（Co-Heart など）
                    "survey_url": str(survey) if survey else None,
                }
        except Exception:
            return empty
        return result
    except BaseException:
        return empty


def load_special_course_name() -> Optional[str]:
    """`st.secrets["brand"]["special_course"]` を読む。設定されていれば
    特別コース内訳セクションのタイトルに使う。未設定なら None
    （データから自動検出）。
    """
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return None
        try:
            name = secrets_obj["brand"]["special_course"]
        except Exception:
            return None
        return str(name) if name else None
    except BaseException:
        return None


def load_theme_name() -> str:
    """`st.secrets["theme"]["preset"]` からテーマ名を読む。無ければ "gold"。

    有効な値:
      - "gold"  ... hajuCS デフォルト（クリーム＆ゴールド）
      - "green" ... Co-HeartCS 用（薄緑）
      - "blue"  ... TOARUHI 用（青系）
      - "red"   ... HAN.d 用（赤系）
    """
    valid = ("gold", "green", "blue", "red")
    try:
        secrets_obj = getattr(st, "secrets", None)
        if secrets_obj is None:
            return "gold"
        try:
            preset = secrets_obj["theme"]["preset"]
        except Exception:
            return "gold"
        preset = str(preset).lower().strip() if preset else "gold"
        return preset if preset in valid else "gold"
    except BaseException:
        return "gold"


# モジュール読み込み時に呼ぶが、内部で全例外を捕まえるので落ちない
SHEETS: dict[str, str] = _load_sheets_from_secrets()

OPS_TAB_NAME = "応対記録"
MONTHLY_TAB_PATTERN = re.compile(r"^\s*(\d{4})年\s*(\d{1,2})月\s*$")

# 応対記録タブの列名 → 英字キー
COLUMN_RENAME = {
    "タイムスタンプ": "timestamp",
    "担当者": "agent",
    "顧客番号　※未購入者・不明は「なし」": "customer_id",
    # HAN.d 固有: TV通販経由の購入かどうか（"TV" / "TV以外"）
    "TVからの購入ですか？": "tv_purchase",
    "商品名": "product",
    "お客様のご希望された内容を選択してください": "request",
    "ご注文いただいているコースを選択してください": "course",
    "定期回数をご選択ください": "subscription_count",
    "継続応援は行いましたか？": "retention_result",
    # プレミアム系ブランドは商品名の見出しが長い注釈付き
    "商品名(複購入の場合は今回のお問い合わせ商品を選択/複数商品の問い合わせの場合は上の記載がある商品を選択)": "product",
    # 特別コース対応内容（ブランドで見出しが異なる）
    "晩酌対応内容": "banshaku_action",           # hajuCS
    "対応内容": "banshaku_action",              # N2 別表記
    "すまいる応援対応内容": "banshaku_action",   # Co-HeartCS
    "シークレット応援対応内容": "banshaku_action",  # プレミアム系ブランド
    # プレミアム系ブランド固有: 特別コースの受取回数
    "プレミアムコースで何回受け取りされていますか？": "premium_receive_count",   # TOARUHI
    "シークレットコースで何回受け取りされていますか？": "premium_receive_count",  # HAN.d
    "解約希望理由を選択してください(複数選択可)": "cancel_reason",
    "VOCの入力があればお願いします！": "voc",
    "温度感が上がってしまった原因の選択をお願いします(複数選択可)": "escalation_cause",
    "内容を簡単にご記載ください(ネガ)": "note_negative",
    "嬉しい内容をご選択ください(複数選択可)": "positive_kind",
    "内容を簡単にご記載ください(ポジ)": "note_positive",
    "自薦する場合はリレーションのURLを貼ってください(しない場合は空欄で送信)": "relation_url",
    # Co-HeartCS 用: キッズ商品利用時のお子様年齢
    "お子様の年齢( ※キッズご使用でお子様の年齢を聞けた場合にご入力ください)": "child_age",
}

SUBSCRIPTION_ORDER = ["初回", "2回目", "3回目", "4回目", "5回以上"]

TEAMS = ["専任", "クロコスマルチ", "全体"]

# Co-HeartCS 用: お子様年齢の学校区分バケット（数値 → 学校ステージ）
AGE_GROUP_ORDER: list[str] = [
    "0-2歳",
    "幼稚園(3-5歳)",
    "小学校低学年(6-8歳)",
    "小学校高学年(9-12歳)",
    "中学生(13-15歳)",
    "高校生以上(16歳〜)",
    "不明",
]
# 後方互換のためのエイリアス
AGE_BUCKET_ORDER = AGE_GROUP_ORDER


def parse_child_age(value: str) -> Optional[int]:
    """お子様の年齢の自由記述から数値（歳）を抽出する。

    優先順:
      1. 「小X」「中X」「高X」の学年パターン → 6+X-1, 12+X, 15+X
      2. 「幼稚園」等のフェーズ文言 → 代表値
      3. 単純な数字 (0〜30)
    抽出できなければ None。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    t = value.strip()
    # 学年パターン（優先）
    m = re.search(r"小\s*(\d)", t)
    if m:
        g = int(m.group(1))
        if 1 <= g <= 6:
            return 5 + g  # 小1=6歳, 小6=11歳
    m = re.search(r"中\s*(\d)", t)
    if m:
        g = int(m.group(1))
        if 1 <= g <= 3:
            return 12 + g  # 中1=13歳, 中3=15歳
    m = re.search(r"高\s*(\d)", t)
    if m:
        g = int(m.group(1))
        if 1 <= g <= 3:
            return 15 + g  # 高1=16歳, 高3=18歳
    # フェーズ文言
    if any(w in t for w in ("赤ちゃん", "乳児", "乳幼児")):
        return 1
    if any(w in t for w in ("幼稚園", "保育園", "年少")):
        return 4
    if "年中" in t:
        return 5
    if "年長" in t:
        return 6
    if "小学校低学年" in t or "小学生低学年" in t:
        return 7
    if "小学校高学年" in t or "小学生高学年" in t:
        return 10
    if "小学生" in t or "小学校" in t:
        return 9  # 代表値
    if "中学生" in t or "中学校" in t:
        return 14
    if "高校生" in t or "高校" in t:
        return 17
    # 純粋な数字
    m = re.search(r"(\d{1,2})", t)
    if m:
        n = int(m.group(1))
        if 0 <= n <= 30:
            return n
    return None


def age_num_to_group(n: Optional[int]) -> str:
    """数値の年齢を学校区分ラベルに変換する。None → "不明"。"""
    if n is None:
        return "不明"
    if n <= 2:
        return "0-2歳"
    if n <= 5:
        return "幼稚園(3-5歳)"
    if n <= 8:
        return "小学校低学年(6-8歳)"
    if n <= 12:
        return "小学校高学年(9-12歳)"
    if n <= 15:
        return "中学生(13-15歳)"
    return "高校生以上(16歳〜)"


def bucket_child_age(value: str) -> str:
    """お子様年齢の自由記述を学校区分（AGE_GROUP_ORDER）に変換する。

    空 → ""
    非空だが数値抽出できない → "不明"
    数値抽出できたら → 学校区分
    """
    if not isinstance(value, str) or not value.strip():
        return ""
    return age_num_to_group(parse_child_age(value))


def age_display_label(n: Optional[int]) -> str:
    """個別年齢の表示ラベル。数値なら "X歳"、None/NaN なら "不明"。

    pandas Series 上では float 化されうるので int キャスト保険を挟む。
    """
    if n is None:
        return "不明"
    try:
        # NaN 保険
        if isinstance(n, float) and n != n:
            return "不明"
        return f"{int(n)}歳"
    except (ValueError, TypeError):
        return "不明"

# 問い合わせ内容の主要カテゴリ（月次シート 4 行目の見出しに合わせる）。
# これに含まれない値はすべて「その他」に丸める。
REQUEST_MAIN_CATEGORIES: list[str] = [
    "解約",
    "新規注文",
    "発送日関連",
    "コース変更",
    "注文内容コース内容確認",
    "再開",
    "商品について",
    "支払い関連",
    "停止済み",
    "登録情報変更",
    "初回受取前停止不可",
    "即切りまちがいいたずら",
]
REQUEST_OTHER_LABEL = "その他"

# 特別コース対応内容カテゴリ
# hajuCS: 晩酌応援コース → 満了系5カテゴリ
# Co-HeartCS: すまいる応援コース → 満了系5 + スマイル開始前系3
BANSHAKU_ORDER: list[str] = [
    # 解約系
    "満了解約",
    "差額あり途中解約",
    "差額なし途中解約",
    "開始前解約",
    # 継続系
    "満了未満継続了承",
    "満了継続応援成功",
    "開始前継続了承",
    # 開始前ムーブ（コース変更）
    "開始前コース変更",
]
BANSHAKU_CANCEL_SET: set[str] = {
    "満了解約", "差額あり途中解約", "差額なし途中解約", "開始前解約",
}
BANSHAKU_RETENTION_SET: set[str] = {
    "満了未満継続了承", "満了継続応援成功", "開始前継続了承",
}
BANSHAKU_COURSE_CHANGE_SET: set[str] = {"開始前コース変更"}


# ─────────────────────────────────────────────
# 解約理由（Google Form の選択肢）
# 事前定義された19項目。それ以外は「その他」= 自由記述扱い。
# ─────────────────────────────────────────────
PREDEFINED_CANCEL_REASONS: list[str] = [
    "お試し",
    "高い",
    "余った",
    "実感できない",
    "経済的に厳しい",
    "体に合わない",
    "ドクターストップ",
    "病院関係",
    "定期認識なし",
    "注文認識なし",
    "他社利用",
    "改善した",
    "引っ越し(国内・不明)",
    "引っ越し(海外)",
    "継続困難",
    "理由なし",
    "プレゼント",
    "家族が反対/勝手に注文",
    "飲みづらい",
]

# 自由記述をキーワードでバケツ分けするルール（上から順に評価、最初にマッチしたものを採用）
FREE_REASON_KEYWORD_RULES: list[tuple[str, list[str]]] = [
    ("認識違い・誤注文", [
        "勘違い", "間違え", "間違って", "思っていた", "思ってた",
        "定期ではな", "通常コースだと", "認識", "誤って",
    ]),
    # hajuCS 特有：肝サプリで「肝臓・肝機能の数値が悪くないから不要」パターン
    ("肝臓数値OK", [
        "肝臓は悪くない", "肝臓が悪くない", "肝臓悪くない",
        "肝臓や",  # 「肝臓や尿酸値の値に効くのをみて不要」
        "肝機能",  # 「肝機能などは悪くない」「肝機能の数値に問題がなかった」
        "健常値", "健康診断", "数値に問題がな",
    ]),
    # hajuCS 特有：ダイエット目的で購入した（＝肝ケア目的ではなかった）パターン
    ("ダイエット目的", [
        "ダイエット", "痩せたい", "減量",
    ]),
    # hajuCS 特有：おなら/便通改善を期待していたパターン
    ("おなら・便通", [
        "おなら", "ガス", "便秘", "下痢", "便通", "排便",
    ]),
    ("家族関係", [
        "家族", "旦那", "主人", "妻", "息子", "娘", "母", "父",
        "夫", "嫁", "義理", "義母", "義父", "親戚", "ご家族",
    ]),
    ("期待違い", [
        "効果と違", "効きめ", "期待", "思ったより", "物足り",
        "変化がな", "変化なし", "実感", "効果を感じ",
    ]),
    ("健康・体調悪化", [
        "病気", "悪化", "むくみ", "むくん", "具合", "体調",
        "副作用", "かゆ", "痒", "アレルギー", "体がむく",
    ]),
    ("引越関連", [
        "引っ越し", "引越", "海外", "転居", "田舎", "帰省",
    ]),
    ("飲用習慣", [
        "飲まなく", "飲めない", "飲むの忘れ", "飲み忘れ", "飲まない",
        "お酒", "飲酒", "禁酒", "断酒",
        "続かない", "続けられ", "定期的に飲",
    ]),
    ("応対不満", [
        "対応が不満", "応対不満", "接客", "対応不満", "対応が悪",
    ]),
    ("必要性なし", [
        "必要ない", "必要なくな", "不要", "やめたい", "やっぱりやめ",
    ]),
    ("電話対応困難", [
        "代理", "伺えず", "電波", "切電", "不通", "聞き取り前",
    ]),
    ("諸事情", [
        "諸事情", "事情", "とりあえず", "いったん", "一旦", "訳あって",
    ]),
    ("施設・入院", [
        "施設", "入院", "介護", "老人ホーム", "ホーム入",
    ]),
    ("様子見・迷い", [
        "様子見", "様子を見", "迷って", "一度止め", "一度やめ", "保留", "考え直",
    ]),
    ("支払い関連", [
        "支払", "未払", "弁護士", "督促", "請求",
    ]),
]


def classify_free_cancel_reason(text: str) -> str:
    """解約理由の自由記述を分類する。

    - 事前定義カテゴリと一致する場合は空文字を返す（＝別集計へ）
    - キーワードルールに一致すれば、そのカテゴリ名
    - どのルールにも一致しなければ「その他(分類不能)」
    """
    if not isinstance(text, str) or not text.strip():
        return ""
    t = text.strip()
    if t in PREDEFINED_CANCEL_REASONS:
        return ""
    for category, keywords in FREE_REASON_KEYWORD_RULES:
        for kw in keywords:
            if kw in t:
                return category
    return "その他(分類不能)"


# ─────────────────────────────────────────────
# 内部ユーティリティ
# ─────────────────────────────────────────────

def _normalize_header(h: str) -> str:
    """列名の先頭に混入している 'ß' などの記号を吸収するため、比較キーを正規化する。"""
    if h is None:
        return ""
    h = unicodedata.normalize("NFKC", h)
    return re.sub(r"^[^\w　-鿿]+", "", h).strip()


def _apply_rename(df: pd.DataFrame) -> pd.DataFrame:
    normalized_map = {_normalize_header(k): v for k, v in COLUMN_RENAME.items()}
    new_cols: dict[str, str] = {}
    for c in df.columns:
        key = _normalize_header(c)
        if key in normalized_map:
            new_cols[c] = normalized_map[key]
    return df.rename(columns=new_cols)


def _normalize_agent(agent: str) -> str:
    """担当者名の表記ゆれを吸収する。

    - 先頭の「ルー」「るう」（カタカナ・ひらがな）を「LU 」に置換
    - 前後の空白トリム
    """
    if not isinstance(agent, str):
        return ""
    s = agent.strip()
    s = re.sub(r"^(?:ルー|るう)\s*", "LU ", s)
    return s


def _extract_agent_display(agent: str) -> str:
    """担当者名（コールセンターのプレフィックスは call_center 列で持つので落とす）。"""
    if not isinstance(agent, str):
        return ""
    return re.sub(r"^(LU|N2)\s*", "", agent.strip())


def _categorize_request(request: str) -> str:
    """お客様のご希望を主要カテゴリに丸める。複数選択（カンマ区切り）の場合は最初に該当したカテゴリを採用。"""
    if not isinstance(request, str) or not request.strip():
        return ""
    for part in (p.strip() for p in request.split(",")):
        if part in REQUEST_MAIN_CATEGORIES:
            return part
    return REQUEST_OTHER_LABEL


def _categorize_banshaku(value: str) -> str:
    """特別コース（晩酌応援 / すまいる応援）対応内容を分類。

    共通カテゴリ:
      - 満了解約
      - 差額あり途中解約 / 差額なし途中解約 （満了未満途中解約から派生）
      - 満了未満継続了承
      - 満了継続応援成功

    Co-HeartCS 固有:
      - スマイル開始前解約
      - スマイル開始前継続了承
      - スマイル開始前コース変更
    """
    if not isinstance(value, str) or not value.strip():
        return ""
    v = value.strip()
    # 共通カテゴリ
    if v == "満了解約":
        return "満了解約"
    if v == "満了未満継続了承":
        return "満了未満継続了承"
    if v == "満了継続応援成功":
        return "満了継続応援成功"
    if "満了未満途中解約" in v:
        return "差額なし途中解約" if "差額なし" in v else "差額あり途中解約"
    # ブランド固有の「開始前」系（Co-HeartCS: スマイル / プレミアム系: シークレット など）
    # プレフィックスを問わず「開始前」を含む記述は共通ラベルに正規化
    if "開始前" in v:
        if "解約" in v:
            return "開始前解約"
        if "継続了承" in v or "継続" in v:
            return "開始前継続了承"
        if "コース変更" in v or "変更" in v:
            return "開始前コース変更"
    return REQUEST_OTHER_LABEL


def _parse_pct(s: str) -> Optional[float]:
    """'99.11%' → 0.9911。 '-' / 空 は None。"""
    if s is None:
        return None
    s = str(s).strip()
    if not s or s == "-":
        return None
    s = s.rstrip("%")
    try:
        return float(s) / 100.0
    except ValueError:
        return None


def _parse_int(s: str) -> Optional[int]:
    if s is None:
        return None
    s = str(s).strip()
    if not s or s == "-":
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _http_get(url: str) -> str:
    with urllib.request.urlopen(url) as r:
        return r.read().decode("utf-8")


# ─────────────────────────────────────────────
# タブ発見
# ─────────────────────────────────────────────

@st.cache_data(ttl=600, show_spinner=False)
def discover_tabs(pub_base: str) -> dict[str, str]:
    """公開シートの `/pubhtml` を parse して {タブ名: gid} を返す。"""
    html = _http_get(f"{pub_base}/pubhtml")
    entries = re.findall(r'items\.push\(\{name:\s*"([^"]+)",[^}]*gid:\s*"(\d+)"', html)
    return {name.strip(): gid for name, gid in entries}


def _normalize_survey_base(url: str) -> str:
    """アンケート用シートURLを CSV エクスポート可能な base URL に整える。
    `.../pubhtml` や `.../pub` などの末尾を除去。
    """
    b = url.strip().rstrip("/")
    for suf in ("/pubhtml", "/pub"):
        if b.endswith(suf):
            b = b[: -len(suf)]
    return b


@st.cache_data(ttl=600, show_spinner=False)
def load_survey_data(survey_url: str) -> "dict[str, pd.DataFrame]":
    """アンケートシートの全タブを取得して {タブ名: DataFrame} を返す。

    - タブが将来増えても自動対応（`/pubhtml` から動的に発見）
    - タイムスタンプ列が空の行は落とす（未回答フォーム行の除外）
    - 失敗したタブはスキップして他タブは返す
    """
    if not survey_url:
        return {}
    base = _normalize_survey_base(survey_url)
    try:
        tabs = discover_tabs(base)
    except Exception:
        return {}
    result: dict[str, pd.DataFrame] = {}
    for name, gid in tabs.items():
        try:
            df = pd.read_csv(_csv_url(base, gid), dtype=str, keep_default_na=False)
        except Exception:
            continue
        if df.empty:
            result[name] = df
            continue
        # タイムスタンプ列を検出
        ts_col = None
        for c in df.columns:
            if "タイムスタンプ" in c or c.lower() == "timestamp":
                ts_col = c
                break
        if ts_col:
            df = df[df[ts_col].astype(str).str.strip() != ""].reset_index(drop=True)
        result[name] = df
    return result


def detect_age_column(df: pd.DataFrame) -> "Optional[str]":
    """アンケートDataFrameから「お子様の年齢」列を推定して返す。
    候補ヒット: "年齢" を含み、"ご年代"・"年代" ではないもの
    """
    if df is None or df.empty:
        return None
    candidates = []
    for c in df.columns:
        cs = str(c)
        if "年齢" in cs:
            # 「ご年代」は保護者側なので除外
            if "年代" in cs and "年齢" not in cs.split("年代", 1)[1]:
                continue
            candidates.append(c)
    if not candidates:
        return None
    # 「お子さま」を含むものを優先
    for c in candidates:
        if "お子さま" in c or "お子様" in c:
            return c
    return candidates[0]


def _csv_url(pub_base: str, gid: str) -> str:
    return f"{pub_base}/pub?gid={gid}&single=true&output=csv"


# ─────────────────────────────────────────────
# 応対記録タブ
# ─────────────────────────────────────────────

@st.cache_data(ttl=600, show_spinner=False)
def _load_ops_one(pub_base: str, gid: str, call_center: str) -> pd.DataFrame:
    try:
        df = pd.read_csv(_csv_url(pub_base, gid), dtype=str, keep_default_na=False)
    except Exception:
        return pd.DataFrame()  # 取得失敗時は空DFで返し、他ブランドは影響なし
    df = _apply_rename(df)

    # ヘッダの1列目がスプシ側で壊れている（例: 「タイムスタンプ」が消えて謎文字列に）ときの
    # サルベージ: 位置 0 の列を timestamp 相当として採用する
    if "timestamp" not in df.columns and len(df.columns) > 0:
        first_col = df.columns[0]
        # 明示的にリネームされる列でなければ = 壊れたヘッダとみなして採用
        if first_col not in COLUMN_RENAME.values():
            df = df.rename(columns={first_col: "timestamp"})

    if "timestamp" not in df.columns:
        # それでも見つからなければ空DFで返す（該当ブランドだけ空表示になる）
        return pd.DataFrame()

    keep = [c for c in df.columns if c in set(COLUMN_RENAME.values())]
    df = df[keep].copy()

    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["timestamp"]).reset_index(drop=True)
    df["date"] = df["timestamp"].dt.normalize()
    df["week"] = df["timestamp"].dt.to_period("W-MON").dt.start_time
    df["month"] = df["timestamp"].dt.to_period("M").dt.start_time

    df["call_center"] = call_center
    df["agent"] = df["agent"].map(_normalize_agent)
    df["agent_name"] = df["agent"].map(_extract_agent_display)

    df["request_category"] = df["request"].map(_categorize_request)
    df["banshaku_category"] = df["banshaku_action"].map(_categorize_banshaku)
    # Co-HeartCS 用: 列が存在すれば年齢派生列を追加
    if "child_age" in df.columns:
        df["child_age_num"] = df["child_age"].map(parse_child_age)
        df["child_age_bucket"] = df["child_age"].map(bucket_child_age)
        # 個別年齢の表示ラベル。child_age が空なら "" のまま
        def _to_label(row):
            if not isinstance(row["child_age"], str) or not row["child_age"].strip():
                return ""
            return age_display_label(row["child_age_num"])
        df["child_age_label"] = df.apply(_to_label, axis=1)
    else:
        df["child_age"] = ""
        df["child_age_num"] = None
        df["child_age_bucket"] = ""
        df["child_age_label"] = ""

    # プレミアム系ブランド用: プレミアムコース受取回数（数値派生）
    if "premium_receive_count" in df.columns:
        df["premium_receive_num"] = pd.to_numeric(
            df["premium_receive_count"], errors="coerce"
        )
    else:
        df["premium_receive_count"] = ""
        df["premium_receive_num"] = None

    # HAN.d 固有: TV通販経由の購入か（"TV" / "TV以外"）
    if "tv_purchase" not in df.columns:
        df["tv_purchase"] = ""

    df["is_cancel"] = df["request"].fillna("").str.contains("解約", na=False)
    df["is_first_time_cancel"] = df["is_cancel"] & (df["subscription_count"] == "初回")
    df["is_banshaku_retention"] = df["banshaku_category"].isin(BANSHAKU_RETENTION_SET)
    df["is_banshaku_cancel"] = df["banshaku_category"].isin(BANSHAKU_CANCEL_SET)

    df["retention_valid"] = df["retention_result"].isin(["成功", "失敗"])
    df["retention_success"] = df["retention_result"] == "成功"

    df["voc_center_word"] = df["voc"] == "消費者センターワードあり"
    df["voc_center_staff"] = df["voc"] == "消費者センター職員からの入電"
    df["voc_shohisho"] = df["voc"].fillna("").str.contains("消費者庁", na=False)
    df["voc_positive"] = df["voc"] == "嬉しいお声"
    df["voc_escalation"] = df["voc"] == "温度感高いなど難しかった応対"

    df["is_escalation"] = df["escalation_cause"].fillna("").str.strip() != ""

    return df


# ─────────────────────────────────────────────
# 月次タブ（応答率・完了率）
# ─────────────────────────────────────────────

# 各チームブロックの列オフセット（row3 の「日付/曜日」の後に続く）
# section header, sub header ペアで抽出するため、実際のパースでは行3のサブヘッダを使う
MONTHLY_METRICS = {
    "完了率": "completion_rate",
    "総発数": "total_dispatch",
    "完了数": "completion_count",
    "応答率": "response_rate",
    "入電数": "incoming_count",
    "応答数": "response_count",
    # ユニーク系（月次シート上は「全体」チームのみに存在）
    "ユニーク完了率": "unique_completion_rate",
    "ユニーク総発数": "unique_total_dispatch",
    "ユニーク完了数": "unique_completion_count",
}


@st.cache_data(ttl=600, show_spinner=False)
def _load_monthly_one(pub_base: str, gid: str, call_center: str, tab_name: str) -> pd.DataFrame:
    """月次タブ 1 個を長形式 DataFrame に変換する。

    各行: date, call_center, team(専任/クロコスマルチ/全体), completion_rate, response_rate, ...
    """
    raw = _http_get(_csv_url(pub_base, gid))
    rows = list(csv_reader_from_string(raw))
    if len(rows) < 5:
        return pd.DataFrame()

    section_row = rows[2]
    sub_row = rows[3]
    # マージセル想定でセクションを前方埋め
    filled_section: list[str] = []
    last = ""
    for s in section_row:
        s = (s or "").strip()
        if s:
            last = s
        filled_section.append(last)

    # (team, metric) → col_index
    col_map: dict[tuple[str, str], int] = {}
    for i, (sec, sub) in enumerate(zip(filled_section, sub_row)):
        sub = (sub or "").strip()
        if sec in TEAMS and sub in MONTHLY_METRICS:
            col_map[(sec, sub)] = i

    records: list[dict] = []
    for r in rows[4:]:
        if not r or not r[0]:
            continue
        # 日付は "2026年07月01日" 形式
        m = re.match(r"^\s*(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", r[0])
        if not m:
            continue
        y, mo, d = map(int, m.groups())
        date = pd.Timestamp(year=y, month=mo, day=d)
        for team in TEAMS:
            row: dict = {
                "date": date,
                "call_center": call_center,
                "team": team,
                "source_tab": tab_name,
            }
            for jp_name, en_name in MONTHLY_METRICS.items():
                idx = col_map.get((team, jp_name))
                if idx is None or idx >= len(r):
                    row[en_name] = None
                    continue
                if jp_name.endswith("率"):
                    row[en_name] = _parse_pct(r[idx])
                else:
                    row[en_name] = _parse_int(r[idx])
            records.append(row)

    return pd.DataFrame.from_records(records)


def csv_reader_from_string(text: str):
    """CSV 文字列を row リストとして返す（csv モジュールを import せずに使うためのショートカット）。"""
    import csv
    return csv.reader(io.StringIO(text))


# ─────────────────────────────────────────────
# 統合ローダ
# ─────────────────────────────────────────────

class LoadResult:
    """`load_data()` の戻り値（Python 3.14 の dataclass 互換性問題を避けて素のクラスで実装）。"""

    __slots__ = ("ops", "rates", "loaded_at", "monthly_tabs")

    def __init__(
        self,
        ops: pd.DataFrame,
        rates: pd.DataFrame,
        loaded_at: pd.Timestamp,
        monthly_tabs: dict,
    ) -> None:
        self.ops = ops                    # 応対記録 (両シート結合、call_center 列付き)
        self.rates = rates                # 月次 応答率・完了率 (長形式)
        self.loaded_at = loaded_at
        self.monthly_tabs = monthly_tabs  # シート名 → 月次タブ名リスト


@st.cache_data(ttl=600, show_spinner="スプレッドシートを取得中…")
def load_data(sheets_key: tuple = ()) -> LoadResult:
    """スプレッドシートを取得。マルチブランドでは選択中ブランドの sheets を渡す。

    Args:
        sheets_key: ((cc_name, url), ...) タプル。空タプルなら module-level `SHEETS`。
                    キャッシュキーとして使うのでハッシュ可能な tuple で渡す。
    """
    if sheets_key:
        sheets_map: dict[str, str] = dict(sheets_key)
    else:
        sheets_map = SHEETS

    ops_frames: list[pd.DataFrame] = []
    rate_frames: list[pd.DataFrame] = []
    monthly_tabs: dict[str, list[str]] = {}

    for cc, base in sheets_map.items():
        tabs = discover_tabs(base)

        # 応対記録
        ops_gid = tabs.get(OPS_TAB_NAME)
        if ops_gid:
            ops_frames.append(_load_ops_one(base, ops_gid, cc))

        # 月次タブ
        monthlys = [
            (name, gid) for name, gid in tabs.items()
            if MONTHLY_TAB_PATTERN.match(name)
        ]
        # 名前順（YYYY年M月）でソート
        def _key(item):
            m = MONTHLY_TAB_PATTERN.match(item[0])
            return (int(m.group(1)), int(m.group(2)))
        monthlys.sort(key=_key)
        monthly_tabs[cc] = [name for name, _ in monthlys]

        for name, gid in monthlys:
            frame = _load_monthly_one(base, gid, cc, name)
            if not frame.empty:
                rate_frames.append(frame)

    ops = (
        pd.concat(ops_frames, ignore_index=True)
        if ops_frames else pd.DataFrame()
    )
    rates = (
        pd.concat(rate_frames, ignore_index=True)
        if rate_frames else pd.DataFrame()
    )

    return LoadResult(
        ops=ops,
        rates=rates,
        loaded_at=pd.Timestamp.now(tz="Asia/Tokyo"),
        monthly_tabs=monthly_tabs,
    )


# ─────────────────────────────────────────────
# フィルタ / 補助
# ─────────────────────────────────────────────

def explode_multi(df: pd.DataFrame, column: str) -> pd.DataFrame:
    """カンマ区切りの複数選択セルを行に展開。"""
    if column not in df.columns or df.empty:
        return df.iloc[0:0].copy() if not df.empty else pd.DataFrame(columns=[column])
    tmp = df.copy()
    tmp[column] = tmp[column].fillna("").str.split(r"\s*,\s*")
    tmp = tmp.explode(column)
    tmp[column] = tmp[column].str.strip()
    return tmp[tmp[column] != ""].reset_index(drop=True)


def apply_ops_filters(
    df: pd.DataFrame,
    *,
    date_from: Optional[pd.Timestamp] = None,
    date_to: Optional[pd.Timestamp] = None,
    call_centers: Optional[list[str]] = None,
    agents: Optional[list[str]] = None,
    products: Optional[list[str]] = None,
    courses: Optional[list[str]] = None,
    requests: Optional[list[str]] = None,
    subscription_counts: Optional[list[str]] = None,
    tv_purchase: Optional[list[str]] = None,
) -> pd.DataFrame:
    out = df
    if date_from is not None:
        out = out[out["date"] >= pd.Timestamp(date_from)]
    if date_to is not None:
        end = pd.Timestamp(date_to) + pd.Timedelta(days=1)
        out = out[out["timestamp"] < end]
    if call_centers:
        out = out[out["call_center"].isin(call_centers)]
    if agents:
        out = out[out["agent"].isin(agents)]
    if courses:
        out = out[out["course"].isin(courses)]
    if requests:
        # request_category（主要カテゴリに丸めた値）で一致判定
        out = out[out["request_category"].isin(requests)]
    if subscription_counts:
        out = out[out["subscription_count"].isin(subscription_counts)]
    if products:
        pat = "|".join(re.escape(p) for p in products)
        out = out[out["product"].fillna("").str.contains(pat, regex=True)]
    if tv_purchase and "tv_purchase" in out.columns:
        out = out[out["tv_purchase"].isin(tv_purchase)]
    return out.reset_index(drop=True)


def apply_rate_filters(
    df: pd.DataFrame,
    *,
    date_from: Optional[pd.Timestamp] = None,
    date_to: Optional[pd.Timestamp] = None,
    call_centers: Optional[list[str]] = None,
    teams: Optional[list[str]] = None,
) -> pd.DataFrame:
    if df.empty:
        return df
    out = df
    if date_from is not None:
        out = out[out["date"] >= pd.Timestamp(date_from)]
    if date_to is not None:
        out = out[out["date"] <= pd.Timestamp(date_to)]
    if call_centers:
        out = out[out["call_center"].isin(call_centers)]
    if teams:
        out = out[out["team"].isin(teams)]
    return out.reset_index(drop=True)


def previous_period(
    date_from: pd.Timestamp, date_to: pd.Timestamp
) -> tuple[pd.Timestamp, pd.Timestamp]:
    date_from = pd.Timestamp(date_from)
    date_to = pd.Timestamp(date_to)
    length = date_to - date_from
    prev_to = date_from - pd.Timedelta(days=1)
    prev_from = prev_to - length
    return prev_from, prev_to
