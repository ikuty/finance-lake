"""東証上場会社情報サービス（www2.jpx.co.jp/tseHpFront/）から、銘柄コード指定で
決算短信・業績予想の修正等のPDFへの直接リンクを取得する。

このサービス固有の免責事項（jpx.co.jp/listing/co-search/01.html）は
「東証は本サービスで公開している情報の利用を制限しておりません」と明記しており、
サイト全体の利用規約（二次利用・再配信を原則禁止）とは別に、この特定サービスの
情報については利用が制限されていない（2026-09-27確認、詳細はdocs/
jpx_disclosure_design.mdの経緯参照）。TDnet自体は開示PDFの二次利用・再配布を
禁止しているため、TDnetは「いつ・どの銘柄が開示したか」の検知のみに使い、
PDF本体はこちらのサービスから取得する設計にしている。

実機解析済みのフォーム送信フロー（Struts系のdispatchパターン、2026-09-27確認）:
  1. GET  /tseHpFront/JJK010010Action.do?Show=Show          → セッションCookie確立
  2. POST /tseHpFront/JJK010010Action.do                     → 銘柄コードで検索
  3. POST /tseHpFront/JJK010030Action.do                     → 銘柄詳細（決算短信
     等の全履歴とPDFへの直接リンクが1レスポンスに含まれる）
いずれもスクリプトからの機械的アクセス（curlのデフォルトUA含む）でボット判定なし
に200 OKで応答することを実機確認済み。
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Protocol


class HttpClientLike(Protocol):
    """このモジュールが必要とする最小限のHTTPクライアントインターフェース
    （http_client.RetryingHttpClientの構造的部分型）。テストではこれを満たす
    フェイクに差し替える。"""

    def get(self, url: str) -> bytes: ...
    def post_form(self, url: str, fields: dict[str, str], referer: str | None = None) -> bytes: ...


SEARCH_PAGE_URL = "https://www2.jpx.co.jp/tseHpFront/JJK010010Action.do?Show=Show"
SEARCH_POST_URL = "https://www2.jpx.co.jp/tseHpFront/JJK010010Action.do"
DETAIL_POST_URL = "https://www2.jpx.co.jp/tseHpFront/JJK010030Action.do"
DISC_HOST = "https://www2.jpx.co.jp"

# 適時開示情報[決算情報]カテゴリの行は、通常企業はid="1101_N"、REIT（投資法人）は
# id="4101_N"を持つ（実機確認、通常企業は2026-09-27・REITは2026-10-11）。他カテゴリ
# [決定事実/発生事実]等は1102・1105・1106・1107・1109等の別プレフィックスを使うため、
# 外側のtable境界を追わずこのidだけで安全に絞り込める。
_ROW_PATTERN = re.compile(
    r'<tr id="(?:1101|4101)_\d+">\s*'
    r'<td align="center">\s*(?P<date>[\d/]+)\s*</td>\s*'
    r'<td\s*>\s*'
    r'<div class="txtLink2">\s*'
    r'<div class="txtLink2_InnerDiv">\s*'
    r'<a href="(?P<href>[^"]+)"[^>]*>\s*(?P<title>.*?)\s*</a>',
    re.S,
)

# REITの決算短信行には、PDFへのリンクに続けてiXBRL（inline XBRL）HTMLファイルへの
# 直リンクが同じ<tr>内に付いている（実機確認、2026-10-11。通常企業向けの決算短信には
# 同種のリンクは確認していない）。1口当たり純資産額・1口当たり利益・1口当たり分配金・
# 発行済投資口総数等が`tse-re-t:`タクソノミの構造化タグとして個別に取得できる
# （EDINET側には存在しない。詳細はdocs/reit_support_design.md参照）。
# 行の境界（次の<tr>の開始、またはこの範囲）を厳密に追わず、次の行の開始位置までの
# 範囲内だけを検索すれば十分（同じ<tr>内に複数のiXBRLリンクが並ぶことはない）。
_IXBRL_HREF_PATTERN = re.compile(r'href="([^"]+-ixbrl\.htm)"')
_MAX_ROW_WINDOW = 3000


@dataclass(frozen=True)
class JpxDisclosure:
    disclosure_date: str  # YYYY/MM/DD (JPXの表示形式のまま)
    title: str
    pdf_url: str
    ixbrl_url: str | None = None


def fetch_company_page(client: HttpClientLike, sec_code: str) -> str:
    """sec_code(EDINETと同じ5桁形式、例'13010')を指定して検索→詳細ページ取得までを行う。
    セッションはclient内蔵のCookie jarで維持される。"""
    client.get(SEARCH_PAGE_URL)
    client.post_form(
        SEARCH_POST_URL,
        {
            "ListShow": "ListShow",
            "sniMtGmnId": "",
            "mgrMiTxtBx": "",
            "eqMgrCd": sec_code,
            "dspSsuPd": "10",
        },
        referer=SEARCH_PAGE_URL,
    )
    body = client.post_form(
        DETAIL_POST_URL,
        {
            "BaseJh": "BaseJh",
            "lstDspPg": "1",
            "dspGs": "10",
            "souKnsu": "1",
            "sniMtGmnId": "JJK010010",
            "dspJnKbn": "0",
            "dspJnKmkNo": "0",
            "mgrCd": sec_code,
            "jjHisiFlg": "1",
        },
        referer=SEARCH_POST_URL,
    )
    return body.decode("utf-8", errors="ignore")


def parse_kessan_disclosures(html: str) -> list[JpxDisclosure]:
    matches = list(_ROW_PATTERN.finditer(html))
    disclosures = []
    for i, m in enumerate(matches):
        href = m.group("href")
        if not href.startswith("http"):
            href = DISC_HOST + href

        window_end = min(m.end() + _MAX_ROW_WINDOW, matches[i + 1].start() if i + 1 < len(matches) else len(html))
        window = html[m.end():window_end]
        ixbrl_match = _IXBRL_HREF_PATTERN.search(window)
        ixbrl_url = None
        if ixbrl_match:
            ixbrl_href = ixbrl_match.group(1)
            ixbrl_url = ixbrl_href if ixbrl_href.startswith("http") else DISC_HOST + ixbrl_href

        disclosures.append(
            JpxDisclosure(
                disclosure_date=m.group("date"), title=m.group("title"), pdf_url=href, ixbrl_url=ixbrl_url
            )
        )
    return disclosures


# 予想の修正の表題に含まれる「何の予想か」を表す語（いずれか1つ＋"修正"で予想の修正とみなす）。
#   - 業績予想: 事業会社の業績予想の修正。「業績予想(連結)の修正に関するお知らせ」のように
#     "業績予想"と"の修正"の間に語が挟まる表記が実在する（実機確認、2026-09-27）ため、
#     連続文字列ではなく語の有無で判定する。
#   - 配当予想: 事業会社の配当予想だけの修正（「配当予想の修正に関するお知らせ」）。
#     DWHの予想配当利回りが使う年間配当予想はこちらで変わる。
#   - 運用状況・分配予想・分配金予想・分配金の予想: REIT（投資法人）の予想の修正。REITは
#     「業績予想」という語を使わず、例えば いちごオフィスリート投資法人(8975) は
#     「2025 年 4 月期の運用状況および分配予想の上方修正のお知らせ」（2024-08-08）、
#     「…運用状況及び分配金の予想の修正に関するお知らせ」という表題で出す。2026-12-17まで
#     "業績予想"を必須にしていたため、REITの予想の修正は1件も検知していなかった。
FORECAST_REVISION_SUBJECT_WORDS = ("業績予想", "配当予想", "運用状況", "分配予想", "分配金予想", "分配金の予想")


def is_forecast_revision_title(title: str) -> bool:
    """予想の修正（業績・配当・REITの運用状況/分配金）の表題か。"""
    return "修正" in title and any(word in title for word in FORECAST_REVISION_SUBJECT_WORDS)


def title_matches_kind(title: str, disclosure_kind: str) -> bool:
    """tdnet_client._match_disclosure_kind()と同じ判定基準（内容の一貫性のため、
    forecast_revisionは同じis_forecast_revision_title()を使う）。"""
    if disclosure_kind == "kessan_tanshin":
        return "決算短信" in title
    if disclosure_kind == "forecast_revision":
        return is_forecast_revision_title(title)
    raise ValueError(f"未知のdisclosure_kind: {disclosure_kind}")


def select_matching_disclosure(
    disclosures: list[JpxDisclosure],
    event_date: str,
    disclosure_kind: str,
    event_title: str | None = None,
    max_days_diff: int = 3,
    exclude_pdf_urls: set[str] | None = None,
) -> JpxDisclosure | None:
    """TDnetで検知したイベント(event_date, disclosure_kind)に対応するJPX側の開示を選ぶ。

    同一銘柄・同日・同種別のTDnet開示が複数存在するケース（実機確認、2026-09-27:
    北海電力(95090)が同日16:00に「業績予想(連結)の修正に関するお知らせ」と
    「2026年度 連結業績予想の修正について」という2件の別文書を出していた）では、
    日付近似だけでは区別できず、異なるTDnetイベントが同じJPX側開示に誤って
    紐付けられてしまう（実際に発生したバグ）。JPX側は通常TDnetと同一のタイトルを
    そのまま掲載しているため、event_titleが渡された場合は完全一致するものを
    最優先で採用する。完全一致が無い場合のみ、開示日がevent_dateに最も近い
    （前後max_days_diff日以内）ものにフォールバックする。
    exclude_pdf_urlsは、同一銘柄内で既に他のイベントに割り当て済みのPDFを
    二重に割り当てないための安全弁（呼び出し側が同一銘柄の複数イベントを
    処理する際に使う）。"""
    event_dt = datetime.date.fromisoformat(event_date)
    exclude = exclude_pdf_urls or set()

    candidates: list[tuple[int, JpxDisclosure]] = []
    for d in disclosures:
        if d.pdf_url in exclude:
            continue
        if not title_matches_kind(d.title, disclosure_kind):
            continue
        try:
            d_dt = datetime.date(*(int(p) for p in d.disclosure_date.split("/")))
        except ValueError:
            continue
        diff = abs((d_dt - event_dt).days)
        if diff > max_days_diff:
            continue
        candidates.append((diff, d))

    if not candidates:
        return None

    if event_title is not None:
        exact = [(diff, d) for diff, d in candidates if d.title == event_title]
        if exact:
            exact.sort(key=lambda pair: pair[0])
            return exact[0][1]

    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


_PDF_MAGIC = b"%PDF"


class GetClientLike(Protocol):
    def get(self, url: str) -> bytes: ...


def download_pdf(client: GetClientLike, pdf_url: str) -> bytes:
    body = client.get(pdf_url)
    if body[:4] != _PDF_MAGIC:
        raise RuntimeError(f"{pdf_url}: PDFとして期待される形式ではありません")
    return body


def download_ixbrl(client: GetClientLike, ixbrl_url: str) -> bytes:
    """REITの決算短信iXBRL（inline XBRL）HTMLファイルを取得する。PDFと異なりUTF-8の
    HTMLなので、先頭バイトでの形式チェックは行わない（サーバーエラー時は後段の
    `<ix:nonFraction`タグ抽出が0件になることで検知できるため、ここでは単純に取得のみ
    行う）。"""
    return client.get(ixbrl_url)
