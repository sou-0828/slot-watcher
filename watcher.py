"""
slot-watcher: 空き枠チェック＋自動予約

公開リポジトリなので、ログ(print)にはサイト名・日時・受付番号などを出さない。
詳しい内容は Discord にだけ送る。

終了コード:
  0 = 正常（空きなし / 通知済み / 停止中）
  1 = 一時的なエラー（次回また試す）
  2 = 致命的エラー（ワークフローを自動で無効化する）
"""

import hashlib
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

JST = timezone(timedelta(hours=9))
STATE_FILE = Path("state/seen.json")      # 通知済みの枠（ハッシュだけ保存）
ERROR_FILE = Path("state/errors.json")    # 連続エラー回数
SCHEDULE_FILE = Path("state/schedule.json")  # 次にチェックする時刻
MIN_INTERVAL_MIN = 5    # チェック間隔の最小（分）
MAX_INTERVAL_MIN = 10   # チェック間隔の最大（分）
MAX_CONSECUTIVE_ERRORS = 3
REQUEST_TIMEOUT = 20


# ---------------- 設定 ----------------

def env(name, default=""):
    return os.environ.get(name, default).strip()


TARGET_URL = env("TARGET_URL")
LOGIN_ID = env("LOGIN_ID")
LOGIN_PASSWORD = env("LOGIN_PASSWORD")
WEBHOOK_URL = env("DISCORD_WEBHOOK_URL")
TARGET_DAYS = [d for d in env("TARGET_DAYS").replace("、", ",").split(",") if d]  # 例: "土,日"
TARGET_DATES_RAW = env("TARGET_DATES")  # 例: "12/12, 12/13, 12/20~12/27"
TARGET_TIMES = [t for t in env("TARGET_TIMES").replace("、", ",").split(",") if t]  # 例: "9:10,16:00"（空なら全部）
APPROVE = env("APPROVE")  # 承認された枠 "2026-12-27|8"（日付|時限）
AUTO_MIN_DAYS = 4          # 自動予約は4日以上先だけ。1〜3日先は承認制（Discordのリンクから）
SETTINGS_URL = "https://sou-0828.github.io/slot-watcher/"
MODE = env("MODE", "notify")  # notify = 通知だけ / auto = 1回に1枠だけ自動予約


def parse_dates(raw, today=None):
    """
    "12/12, 2026-12-13, 12/20~12/27" → {date, ...}
    年を省略したら、今日以降で一番近い日付として扱う。
    """
    today = today or datetime.now(JST).date()

    def one(s):
        s = s.strip().replace("-", "/")
        parts = [int(p) for p in s.split("/")]
        if len(parts) == 3:
            return datetime(parts[0], parts[1], parts[2]).date()
        m, d = parts
        cand = datetime(today.year, m, d).date()
        if cand < today:
            cand = datetime(today.year + 1, m, d).date()
        return cand

    result = set()
    for token in raw.replace("、", ",").replace("～", "~").split(","):
        token = token.strip()
        if not token:
            continue
        if "~" in token:
            a, b = (one(x) for x in token.split("~", 1))
            while a <= b:
                result.add(a)
                a += timedelta(days=1)
        else:
            result.add(one(token))
    return result


# ---------------- サーバー停止時間 ----------------
# 予約サイトの受付時間（ログイン画面の記載より）
#   月〜土: 6:00〜20:00, 21:00〜翌5:00  → 20:00〜21:00 は停止
#   日・祝: 6:00〜18:00, 19:30〜翌5:00  → 18:00〜19:30 は停止
#   毎日 5:00〜6:00 も停止

def is_sunday_or_holiday(d):
    if d.weekday() == 6:
        return True
    try:
        import jpholiday
        return jpholiday.is_holiday(d)
    except ImportError:
        return False


def in_maintenance(now):
    minutes = now.hour * 60 + now.minute
    if 5 * 60 <= minutes < 6 * 60:
        return True
    if is_sunday_or_holiday(now.date()):
        return 18 * 60 <= minutes < 19 * 60 + 30
    return 20 * 60 <= minutes < 21 * 60


# ---------------- Discord ----------------

def notify(text):
    """Discordに送る。失敗してもログには中身を出さない。"""
    if not WEBHOOK_URL:
        print("Webhook未設定")
        return False
    try:
        r = requests.post(WEBHOOK_URL, json={"content": text[:1900]}, timeout=REQUEST_TIMEOUT)
        return r.status_code in (200, 204)
    except requests.RequestException:
        print("Discord送信失敗")
        return False


def redact(text):
    """エラー文からURL・ID・パスワードを伏せる"""
    import re
    text = re.sub(r"https?://\S+", "[URL]", text)
    for secret in (LOGIN_ID, LOGIN_PASSWORD, WEBHOOK_URL, TARGET_URL):
        if secret:
            text = text.replace(secret, "[伏せ字]")
    return text


# ---------------- 状態の保存 ----------------

def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def slot_key(slot):
    """枠をハッシュ化（キャッシュを誰かに見られても中身がわからないように）"""
    raw = f"{slot['date']}|{slot['period']}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------- サイト操作 ----------------
# 画面の流れ（2026-12-13に確認）
#   login.asp  … USERID / USERPASSWD / COOKIE(hidden) を cartype.asp にPOST
#   cartype.asp … 車種(CARTYPE=AT)を選んで reservelist.asp へ
#   reservelist.asp … 表のマス class="Free"=空き / "Have"=自分の予約 / "Empty"=埋まり
#                     予約は R_DATE / PERIOD / CANCELFLG=0 を confirm.asp にPOST
# 文字コードは Shift_JIS

from urllib.parse import urljoin

PERIOD_TIMES = ["9:10", "10:10", "11:10", "12:10", "13:00", "14:00",
                "15:00", "16:00", "17:10", "18:10", "19:10"]   # PERIOD 1〜11
WEEKDAYS = "月火水木金土日"


class LoginFailed(Exception):
    """ログイン失敗（IDかパスワードが違う）。パスワードロック(累積5回)を防ぐため即停止する。"""


class LoginRefused(Exception):
    """ログインできなかったが、パスワード違いではない（夜間の処理中など）。一時的なエラー扱い。"""


class SiteChanged(Exception):
    """画面の作りが想定と違う。誤操作を防ぐため停止する。"""


def _soup(resp):
    from bs4 import BeautifulSoup
    resp.encoding = "cp932"
    return BeautifulSoup(resp.text, "html.parser")


def _form_data(form):
    """フォームの hidden / select / text の値をそのまま集める"""
    data = {}
    for el in form.find_all(["input", "select"]):
        name = el.get("name")
        if not name:
            continue
        if el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            data[name] = opt.get("value", opt.get_text(strip=True)) if opt else ""
        elif el.get("type", "text").lower() in ("hidden", "text", "password"):
            data[name] = el.get("value", "")
    return data


def _post_form(session, page_url, form, extra=None):
    data = _form_data(form)
    data.update(extra or {})
    url = urljoin(page_url, form.get("action") or page_url)
    r = session.post(url, data={k: v.encode("cp932") if isinstance(v, str) else v
                                for k, v in data.items()},
                     timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return r


def _url_msg(url):
    import re
    from urllib.parse import unquote_to_bytes
    m = re.search(r"[?&]msg=([^&]*)", url)
    return unquote_to_bytes(m.group(1).replace("+", " ")).decode("cp932", "replace") if m else ""


def _token_rejected(url):
    """「IDまたはパスワードが不正です。 3」= 合言葉(COOKIE)が通らなかった。
    存在しないIDで試すと、合言葉が正しければ「3501:ユーザーＩＤが間違っています」、
    合言葉が無い・壊れていると「…不正です。 3」になる（2026/12/16 確認）。
    パスワード違いは別のメッセージなので、これはパスワードロックの回数には入らない。"""
    msg = _url_msg(url).strip()
    import re
    return re.search(r"不正です。\s*3$", msg) is not None


def login(session):
    """
    ログインして予約状況の画面まで進む。戻り値は (reservelist の Response)。
    - リトライは絶対にしない
    - 失敗したら LoginFailed を投げる
    - ページ表示から3分以内に送信する（すぐ送るので問題なし）
    """
    # ログイン画面の隠し欄 COOKIE は1分ごとに変わる合言葉。これが通らないとサイトは
    # 「IDまたはパスワードが不正です。 3」を返す（IDやパスワードを見る前の段階）。
    # たまに正しく受け取った合言葉でも通らないことがあるので、そのときだけ
    # 合言葉が切り替わるのを待って、新しい画面からもう1回だけ送る。
    for attempt in range(2):
        r = session.get(TARGET_URL, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        soup = _soup(r)
        form = soup.find("input", attrs={"name": "USERPASSWD"})
        form = form.find_parent("form") if form else None
        if not form:
            raise SiteChanged("ログイン画面にパスワード欄がない")
        tok = soup.find("input", attrs={"name": "COOKIE"})
        tok_len = len((tok.get("value") or "").strip()) if tok else -1
        r2 = _post_form(session, r.url, form, {"USERID": LOGIN_ID, "USERPASSWD": LOGIN_PASSWORD})
        if _token_rejected(r2.url):
            print(f"合言葉(COOKIE)が通らなかった（{attempt + 1}回目, 長さ{tok_len}）")
            if attempt == 0:
                time.sleep(65)
                continue
            raise LoginRefused("ログイン画面の合言葉が2回続けて通らなかった")
        break
    soup2 = _soup(r2)
    if "msg=" in r2.url or soup2.find("input", attrs={"name": "USERPASSWD"}):
        # 画面の「確認:」欄のメッセージで、パスワード違いかどうかを見分ける
        import re
        from urllib.parse import unquote_to_bytes
        msg = ""
        m = re.search(r"[?&]msg=([^&]*)", r2.url)
        if m:
            msg = unquote_to_bytes(m.group(1).replace("+", " ")).decode("cp932", "replace")
        text = msg + " " + soup2.get_text(" ", strip=True)
        # 迷ったら止める側に倒す（パスワードロックを防ぐため）
        if "不正" in text or "パスワード" in msg or not msg:
            raise LoginFailed(redact(msg)[:100])
        raise LoginRefused(redact(msg)[:100])

    # 車種選択: CARTYPE の選択肢から AT を選んで送る
    sel = soup2.find("select", attrs={"name": "CARTYPE"})
    if not sel:  # 夜間のお知らせ画面などのことがあるので一時エラー扱い
        raise LoginRefused("車種選択がない: " + _page_msg(r2)[:150])
    at = next((o for o in sel.find_all("option")
               if o.get_text(strip=True).replace("Ａ", "A").replace("Ｔ", "T") == "AT"), None)
    if not at:
        raise SiteChanged("車種ATがない")
    global CARTYPE_PAGE
    CARTYPE_PAGE = (r2.url, sel.find_parent("form"), sel)
    time.sleep(1)
    r3 = _post_form(session, r2.url, sel.find_parent("form"),
                    {"CARTYPE": at.get("value", at.get_text(strip=True))})
    if "予約状況" not in _soup(r3).get_text():  # 夜間の処理中などで一時的に起きる
        raise LoginRefused("予約状況の画面に進めない: " + _page_msg(r3)[:150])
    return r3


def _parse_date(label, today):
    """'01/08(金)' → date（年は今日以降で一番近い日）"""
    m, d = int(label[0:2]), int(label[3:5])
    cand = datetime(today.year, m, d).date()
    if cand < today - timedelta(days=7):
        cand = datetime(today.year + 1, m, d).date()
    return cand


READ_KIND = "AT"   # 表で「自分の予約」として扱う種類（技能=AT、効果測定=仮効）


def read_table(resp):
    """予約状況の表を読む。戻り値: [{date, weekday, period, time, state}] state=free/have"""
    soup = _soup(resp)
    today = datetime.now(JST).date()
    out = []
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) != 12:
            continue
        head = tds[0].get_text(strip=True)
        if len(head) < 5 or head[2] != "/" or not head[:2].isdigit():
            continue
        d = _parse_date(head, today)
        for i, td in enumerate(tds[1:]):
            cls = " ".join(td.get("class", []))
            state = "free" if "Free" in cls else "have" if "Have" in cls else None
            if state == "have":
                # 自分の予約の中には、技能(AT)以外（仮免の効果測定「仮効」、応急救護など）も
                # 同じ表に出てくる。技能だけを扱い、それ以外は入れ替えや取り消しの対象にしない
                txt = td.get_text(strip=True).translate(str.maketrans("ＡＴ", "AT")).replace(" ", "").replace("　", "")
                if txt and READ_KIND not in txt:
                    state = None
            if state:
                out.append({"date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()],
                             "period": str(i + 1), "time": PERIOD_TIMES[i], "state": state})
    if not out and "予約状況" not in soup.get_text():
        raise SiteChanged("表が読めない")
    return out


CARTYPE_PAGE = None   # 車種選択の画面（仮効のチェックで使い回す）
KAKO_FILE = Path("state/kako.json")   # 通知済みの仮効の空き
KAKO_UNTIL = env("KAKO_UNTIL") or "2026-12-28"   # この日までの仮効の空きを通知する（空ならチェックしない: "off"）


def kako_check(session, have):
    """仮免前の効果測定（仮効）の表を見る。
    - 仮効の予約を持っていれば、それより早い空きが出たときに前倒しする（早い枠を取ってから遅い枠を取り消す）
    - 持っていなければ、KAKO_UNTIL までの新しい空きを通知する"""
    global READ_KIND
    if KAKO_UNTIL.lower() == "off" or not CARTYPE_PAGE:
        return
    url, form, sel = CARTYPE_PAGE
    opt = next((o for o in sel.find_all("option") if "仮効" in o.get_text(strip=True)), None)
    if not opt:
        print("仮効: 車種の選択肢にない")
        return
    time.sleep(1)
    r = _post_form(session, url, form, {"CARTYPE": opt.get("value", opt.get_text(strip=True))})
    if "予約状況" not in _soup(r).get_text():
        print("仮効: 予約状況に進めない")
        return
    READ_KIND = "仮効"
    try:
        _kako(session, r, have)
    finally:
        READ_KIND = "AT"


def _kako(session, r, have):
    today = datetime.now(JST).date()
    key = lambda x: (x["date"], int(x["period"]))
    busy = {(h["date"], h["period"]) for h in have}   # 技能と同じ時間はだめ
    rows = read_table(r)
    mine = sorted([x for x in rows if x["state"] == "have"], key=key)
    free = sorted([x for x in rows if x["state"] == "free"
                   and datetime.fromisoformat(x["date"]).date() > today
                   and (x["date"], x["period"]) not in busy
                   and not (datetime.fromisoformat(x["date"]).date().weekday() < 5 and int(x["period"]) >= 10)], key=key)
    failed = load_json(FAIL_FILE, {})
    now = time.time()
    if mine and env("KAKO_SWAP") != "on":   # 仮効の予約は固定（入れ替えたいときは KAKO_SWAP=on）
        print(f"仮効: 予約 {label(mine[0])}（固定中なので入れ替えない）")
        print("仮効の空き: " + ("、".join(label(x) for x in free[:10]) or "なし"))
        return
    if mine:
        cur = mine[0]
        # 技能と同じ日で、前後3時限以内の枠なら、教習所に2回来なくていい
        def near(x):
            return any(h["date"] == x["date"] and 1 <= abs(int(h["period"]) - int(x["period"])) <= 3 for h in have)
        ok = [x for x in free if now - failed.get("kako-" + slot_key(x), 0) > FAIL_COOLDOWN]
        if near(cur):   # 今の枠が技能の近く → 技能の近くで、もっと早い枠だけ
            want = next((x for x in ok if near(x) and key(x) < key(cur)), None)
        else:           # 技能の近くの枠があればそれを最優先、なければもっと早い枠
            want = next((x for x in ok if near(x)), None) or next((x for x in ok if key(x) < key(cur)), None)
        print(f"仮効: 予約 {label(cur)} / 入れ替え先 {'あり' if want else 'なし'}")
        if not want:
            return
        time.sleep(2)
        if book(session, r, want):
            time.sleep(1)
            if cancel(session, LAST_LIST or r, cur):
                notify(f"🔁 仮効を入れ替えました\n・取った: {label(want)}\n・取り消した: {label(cur)}")
            else:
                notify(f"⚠️ 仮効の早い枠は取れたけど、元の予約を取り消せませんでした\n・取った: {label(want)}\n・残っている: {label(cur)}\n予約サイトで確認してください")
            return
        # 1つしか持てない場合: 遅い枠を取り消してから早い枠を取る（だめなら取り直す）
        time.sleep(1)
        res = swap(session, LAST_LIST or r, want, cur)
        if res == "ok":
            notify(f"🔁 仮効を入れ替えました\n・取った: {label(want)}\n・取り消した: {label(cur)}")
        elif res == "lost":
            notify(f"🚨 仮効の前倒しに失敗して、元の予約も取り直せませんでした\n・消えた予約: {label(cur)}\n予約サイトを確認してください")
        else:
            failed["kako-" + slot_key(want)] = now
            save_json(FAIL_FILE, failed)
            print("仮効: 前倒しできず " + res)
        return
    until = datetime.fromisoformat(KAKO_UNTIL).date()
    free = [x for x in free if datetime.fromisoformat(x["date"]).date() <= until]
    seen = load_json(KAKO_FILE, {})
    new = [x for x in free if f"{x['date']}-{x['period']}" not in seen]
    save_json(KAKO_FILE, {f"{x['date']}-{x['period']}": 1 for x in free})
    print(f"仮効: 空き{len(free)}件（新しい空き{len(new)}件）")
    if new:
        notify("📝 仮効（効果測定）に空きが出ました\n" + "\n".join("・" + label(x) for x in new)
               + "\n予約はしていません。取るなら予約サイトで「仮効」を選んでください\n" + TARGET_URL)


def fetch_slots(session):
    """空き枠と自分の予約を返す: (free, have, reservelist_response)"""
    r = login(session)
    rows = read_table(r)
    free = [x for x in rows if x["state"] == "free"]
    have = [x for x in rows if x["state"] == "have"]
    return free, have, r


LAST_BOOK_MSG = ""   # 予約に失敗したときの画面の文言（Discordにだけ送る）
FAIL_FILE = Path("state/failed.json")   # 予約に失敗した枠（しばらく再挑戦しない）
FAIL_COOLDOWN = 3 * 3600
CAP_FILE = Path("state/cap.json")   # 予約の持ち分の上限（3201エラーで分かった数）


def _page_msg(resp):
    import re
    t = _soup(resp).get_text(" ", strip=True)
    t = re.sub(r"\S+\s+\S+\s*様", "〇〇様", t)
    return redact(t)[:300]


LAST_LIST = None   # 最後に読んだ予約状況の画面（続けて操作するときに使う）


def _submit(session, list_resp, slot, cancel=False):
    """
    1枠を予約（cancel=Trueなら取消）する。
    予約状況の画面のフォーム（confirm.asp）に日付・時限を入れて送り、
    確認画面が出たらそのフォームをもう一度送る。最後に表を読み直して確かめる。
    """
    global LAST_BOOK_MSG, LAST_LIST
    soup = _soup(list_resp)
    sel = soup.find("select", attrs={"name": "R_DATE"})
    if not sel:
        raise SiteChanged("予約フォームがない")
    m, d = slot["date"][5:7], slot["date"][8:10]
    opt = next((o for o in sel.find_all("option") if o.get_text(strip=True).startswith(f"{m}/{d}")), None)
    if not opt:
        return False
    r = _post_form(session, list_resp.url, sel.find_parent("form"),
                   {"R_DATE": opt.get("value"), "PERIOD": slot["period"], "CANCELFLG": "1" if cancel else "0"})
    LAST_BOOK_MSG = "確認画面: " + _page_msg(r)
    # 確認画面: 「戻る」などではない送信ボタンがあるフォームを送る
    stop_words = ("戻る", "キャンセル", "最新", "いいえ", "中止") + (() if cancel else ("取消",))
    s2 = _soup(r)
    for f in s2.find_all("form"):
        btns = [b for b in f.find_all("input") if b.get("type", "").lower() in ("submit", "button")]
        labels = "".join(b.get("value", "") for b in btns)
        if btns and not any(w in labels for w in stop_words):
            time.sleep(1)
            r = _post_form(session, r.url, f)
            LAST_BOOK_MSG += "\n完了画面: " + _page_msg(r)
            break
    # 表を読み直して確かめる
    time.sleep(1)
    s3 = _soup(r)
    back = s3.find("form", action=lambda a: a and "reservelist" in a.lower())
    if back:
        r = _post_form(session, r.url, back)
    if "予約状況" in _soup(r).get_text():
        LAST_LIST = r
        rows = read_table(r)
    else:
        rows = []
    mine = any(x["state"] == "have" and x["date"] == slot["date"] and x["period"] == slot["period"] for x in rows)
    return (not mine and bool(rows)) if cancel else mine


def book(session, list_resp, slot):
    return _submit(session, list_resp, slot)


def cancel(session, list_resp, slot):
    return _submit(session, list_resp, slot, cancel=True)


def _key(x):
    return (x["date"], int(x["period"]))


def pick_swap(want, have, today):
    """
    want を取るために手放す予約を選ぶ（いちばん遅い予約）。
    want より後の日で、2日以上先（前日までに取り消せばキャンセル料なし）のものだけ。
    """
    later = [h for h in have if h["date"] > want["date"] and days_ahead(h, today) >= 2]
    return max(later, key=_key) if later else None


def swap(session, list_resp, want, give):
    """give を取り消して want を取る。want が取れなければ give を取り直す。"""
    if not cancel(session, list_resp, give):
        return "cancel_failed"
    time.sleep(1)
    if book(session, LAST_LIST, want):
        return "ok"
    time.sleep(1)
    return "rebooked" if book(session, LAST_LIST, give) else "lost"


def basic_ok(slot, have):
    """予約できる枠か（自動・承認どちらでも守るルール）"""
    d = datetime.fromisoformat(slot["date"]).date()
    if d.weekday() < 5 and int(slot["period"]) >= 10:   # 土日プラス: 平日は18:00まで
        return False
    if any(h["date"] == slot["date"] for h in have):     # ネット予約は1日1時限
        return False
    return True


def days_ahead(slot, today):
    return (datetime.fromisoformat(slot["date"]).date() - today).days


def can_auto_book(slot, have, today):
    """自動予約してよい枠か（4日以上先だけ）"""
    return days_ahead(slot, today) >= AUTO_MIN_DAYS and basic_ok(slot, have)


def needs_approval(slot, have, today):
    """1〜3日先の枠は承認制（当日は取らない）"""
    return 1 <= days_ahead(slot, today) < AUTO_MIN_DAYS and basic_ok(slot, have)


def approve_link(slot):
    return f"{SETTINGS_URL}#approve-{slot['date'].replace('-', '')}-{slot['period']}"


def label(slot):
    return f"{slot['date'][5:].replace('-', '/')}（{slot['weekday']}）{slot['time']}〜"


def run_approved():
    """承認された1枠だけ予約し、カレンダーも更新する"""
    _run_approved()
    if LAST_LIST is not None:
        update_calendar([x for x in read_table(LAST_LIST) if x["state"] == "have"])


def _run_approved():
    try:
        date_s, period = APPROVE.split("|")
        datetime.fromisoformat(date_s)
        assert period.isdigit()
    except (ValueError, AssertionError):
        notify("⛔ 承認リンクの形式が正しくありません")
        return
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0"
    free, have, list_resp = fetch_slots(session)
    slot = next((s for s in free if s["date"] == date_s and s["period"] == period), None)
    if not slot:
        notify(f"⚠️ もう埋まっていました\n・{date_s[5:].replace('-', '/')} {PERIOD_TIMES[int(period)-1]}〜")
        print("承認予約: 空きなし")
        return
    if not basic_ok(slot, have):
        notify(f"⚠️ この枠はネットでは予約できません（同じ日に予約済み、または平日18時以降）\n・{label(slot)}")
        print("承認予約: ルール外")
        return
    time.sleep(1)
    if book(session, list_resp, slot):
        warn = "\n※ 明日の枠はキャンセルできません" if days_ahead(slot, datetime.now(JST).date()) <= 1 else ""
        notify(f"✅ 承認された枠を予約しました\n・{label(slot)}{warn}")
        print("承認予約: 成功")
    else:
        if "3201" in LAST_BOOK_MSG or "持分の制限" in LAST_BOOK_MSG:
            save_json(CAP_FILE, {"cap": len(have)})
            give = pick_swap(slot, have, datetime.now(JST).date())
            if not give:
                notify(f"⏸ 予約の持ち分が上限で、手放せる予約もないので取れませんでした\n・{label(slot)}")
                return
            res = swap(session, LAST_LIST or list_resp, slot, give)
            msgs = {"ok": f"🔁 承認された枠を前倒しで取りました\n・取った: {label(slot)}\n・取り消した: {label(give)}",
                    "rebooked": f"⚠️ 取れませんでした（取り消した予約は取り直しました）\n・{label(slot)}",
                    "lost": f"🚨 前倒しに失敗して、取り消した予約も取り直せませんでした\n・消えた予約: {label(give)}\n予約サイトを確認してください",
                    "cancel_failed": f"⚠️ 取り消しができなかったので取れませんでした\n・{label(slot)}"}
            notify(msgs[res])
            print("承認予約(前倒し): " + res)
        else:
            notify(f"⚠️ 予約できませんでした\n・{label(slot)}\n{LAST_BOOK_MSG}")
        print("承認予約: 失敗")


# ---------------- カレンダー（iPhoneで照会する .ics を秘密のGistに置く） ----------------
GIST_TOKEN = env("GIST_TOKEN")
CAL_FILE = "kyoshu.ics"
CAL_STATE = Path("state/calendar.json")


def _ics(have):
    """予約の一覧を .ics にする（名前や番号は入れない）"""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//slot-watcher//JP", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:教習の予約", "X-WR-TIMEZONE:Asia/Tokyo", "REFRESH-INTERVAL;VALUE=DURATION:PT30M",
             "BEGIN:VTIMEZONE", "TZID:Asia/Tokyo", "BEGIN:STANDARD", "DTSTART:19700101T000000",
             "TZOFFSETFROM:+0900", "TZOFFSETTO:+0900", "TZNAME:JST", "END:STANDARD", "END:VTIMEZONE"]
    for h in sorted(have, key=lambda x: (x["date"], int(x["period"]))):
        hh, mm = h["time"].split(":")
        start = datetime.fromisoformat(h["date"]).replace(hour=int(hh), minute=int(mm))
        end = start + timedelta(minutes=50)
        fmt = lambda d: d.strftime("%Y%m%dT%H%M%S")
        lines += ["BEGIN:VEVENT", f"UID:{h['date']}-{h['period']}@slot-watcher",
                  f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
                  f"DTSTART;TZID=Asia/Tokyo:{fmt(start)}", f"DTEND;TZID=Asia/Tokyo:{fmt(end)}",
                  f"SUMMARY:【教習所】技能教習（AT）{int(h['period'])}時限",
                  "BEGIN:VALARM", "TRIGGER:-PT60M", "ACTION:DISPLAY", "DESCRIPTION:教習", "END:VALARM",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def update_calendar(have):
    """予約が変わったときだけGistを書き換える。初回はGistを作ってDiscordに登録用URLを送る"""
    if not GIST_TOKEN:
        return
    import hashlib
    body = _ics(have)
    digest = hashlib.sha256("|".join(sorted(f"{h['date']}-{h['period']}" for h in have)).encode()).hexdigest()
    st = load_json(CAL_STATE, {})
    if st.get("digest") == digest and st.get("gist"):
        return
    hdr = {"Authorization": f"Bearer {GIST_TOKEN}", "Accept": "application/vnd.github+json"}
    try:
        gid = st.get("gist")
        if not gid:  # キャッシュが消えていても、前に作ったGistを探して使い回す
            r = requests.get("https://api.github.com/gists?per_page=100", headers=hdr, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            gid = next((g["id"] for g in r.json() if CAL_FILE in g.get("files", {})), None)
        payload = {"files": {CAL_FILE: {"content": body}}}
        if gid:
            r = requests.patch(f"https://api.github.com/gists/{gid}", headers=hdr, json=payload, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
        else:
            payload.update({"description": "kyoshu calendar", "public": False})
            r = requests.post("https://api.github.com/gists", headers=hdr, json=payload, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            g = r.json()
            gid = g["id"]
            user = g["owner"]["login"]
            notify("📅 教習のカレンダーを作りました。iPhoneでこのリンクを開いて「照会」を押してください\n"
                   f"webcal://gist.githubusercontent.com/{user}/{gid}/raw/{CAL_FILE}")
        save_json(CAL_STATE, {"gist": gid, "digest": digest})
        print("カレンダー更新")
    except Exception as e:
        print(f"カレンダー更新に失敗: {type(e).__name__}")  # 本体の動きは止めない


# ---------------- 停止中の目印（Gistに置く。workflowは無効化しない） ----------------
# workflowを無効化すると、外部cron（cron-job.org）からの起動がエラーになり続けて
# cron-job.org側でジョブが自動でオフになってしまうため、目印だけ残して起動はすぐ終わらせる。
STATUS_FILE = "status.json"
LOGINFAIL_FILE = Path("state/loginfail.json")
RESUME = env("RESUME") == "true"


def _gist_hdr():
    return {"Authorization": f"Bearer {GIST_TOKEN}", "Accept": "application/vnd.github+json"}


def _gist_id():
    gid = load_json(CAL_STATE, {}).get("gist")
    if gid:
        return gid
    r = requests.get("https://api.github.com/gists?per_page=100", headers=_gist_hdr(), timeout=REQUEST_TIMEOUT)
    r.raise_for_status()
    return next((g["id"] for g in r.json() if CAL_FILE in g.get("files", {})), None)


def read_stop():
    """停止中なら理由を返す。読めなければ None（止まっていない扱い）"""
    if not GIST_TOKEN:
        return load_json(Path("state/stopped.json"), {}).get("reason")
    try:
        gid = _gist_id()
        if not gid:
            return None
        r = requests.get(f"https://api.github.com/gists/{gid}", headers=_gist_hdr(), timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        f = r.json().get("files", {}).get(STATUS_FILE)
        return json.loads(f["content"]).get("stopped") if f else None
    except Exception as e:
        print(f"停止状態を読めませんでした: {type(e).__name__}")
        return None


def write_stop(reason):
    """停止中の目印を書く（reason=Noneで解除）。成功したらTrue"""
    save_json(Path("state/stopped.json"), {"reason": reason} if reason else {})
    if not GIST_TOKEN:
        return False
    try:
        gid = _gist_id()
        if not gid:
            return False
        body = json.dumps({"stopped": reason, "at": datetime.now(JST).isoformat(timespec="minutes")}, ensure_ascii=False)
        r = requests.patch(f"https://api.github.com/gists/{gid}", headers=_gist_hdr(),
                           json={"files": {STATUS_FILE: {"content": body}}}, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        return True
    except Exception as e:
        print(f"停止状態を書けませんでした: {type(e).__name__}")
        return False


def stop(reason):
    """止める。目印を書けたら0（workflowはそのまま）、書けなければ2（従来どおりworkflowを無効化）"""
    if write_stop(reason):
        print("停止中の目印を書きました")
        return 0
    return 2


# ---------------- メイン ----------------

def run_check():
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0"

    slots, have, list_resp = fetch_slots(session)   # 失敗時は LoginFailed / SiteChanged

    if TARGET_DAYS:
        slots = [s for s in slots if s.get("weekday") in TARGET_DAYS]
    if TARGET_DATES_RAW:
        dates = {d.isoformat() for d in parse_dates(TARGET_DATES_RAW)}
        slots = [s for s in slots if s.get("date") in dates]
    if TARGET_TIMES:
        slots = [s for s in slots if s.get("time") in TARGET_TIMES]
    slots.sort(key=lambda s: (s["date"], int(s["period"])))

    # 自動予約（1回の実行で1枠だけ）
    booked = None
    if MODE == "auto":
        today = datetime.now(JST).date()
        failed = {k: t for k, t in load_json(FAIL_FILE, {}).items() if time.time() - t < FAIL_COOLDOWN}
        cap = load_json(CAP_FILE, {}).get("cap")
        at_cap = cap is not None and len(have) >= cap
        cand = next((s for s in slots if can_auto_book(s, have, today) and slot_key(s) not in failed), None)
        cand0 = cand
        if cand and at_cap:
            give = pick_swap(cand, have, today)
            if give:
                time.sleep(2)
                res = swap(session, list_resp, cand, give)
                if res == "ok":
                    booked = cand
                    have = [h for h in have if h is not give] + [cand]
                    notify(f"🔁 前倒ししました\n・取った: {label(cand)}\n・取り消した: {label(give)}")
                elif res == "rebooked":
                    failed[slot_key(cand)] = time.time()
                    notify(f"⚠️ 前倒しできませんでした（取り消した予約は取り直しました）\n・狙った枠: {label(cand)}\n{LAST_BOOK_MSG}")
                elif res == "lost":
                    notify(f"🚨 前倒しに失敗して、取り消した予約も取り直せませんでした\n・狙った枠: {label(cand)}\n・消えた予約: {label(give)}\n予約サイトを確認してください")
                    save_json(FAIL_FILE, failed)
                    raise SiteChanged("前倒しの失敗で止めました")
                else:
                    failed[slot_key(cand)] = time.time()
                    notify(f"⚠️ 取り消しができなかったので前倒しはやめました\n・狙った枠: {label(cand)}\n{LAST_BOOK_MSG}")
                print("前倒し: " + res)
            else:
                print("予約の持ち分が上限で、手放せる予約がないので休み")
            cand = None
        if cand:
            time.sleep(2)
            if book(session, list_resp, cand):
                booked = cand
                have.append(cand)
                cap = load_json(CAP_FILE, {}).get("cap")
                if cap is not None and len(have) > cap:
                    save_json(CAP_FILE, {"cap": len(have)})
                notify(f"✅ 予約しました\n・{label(cand)}")
                print("自動予約: 1件成功")
            else:
                if "3201" in LAST_BOOK_MSG or "持分の制限" in LAST_BOOK_MSG:
                    save_json(CAP_FILE, {"cap": len(have)})
                    notify(f"⏸ 予約の持ち分が上限（{len(have)}つ）なので予約できませんでした\n・{label(cand)}\n"
                           "次のチェックから、いちばん遅い予約と入れ替えて手前の枠を取ります（前倒し）")
                else:
                    failed[slot_key(cand)] = time.time()
                    notify(f"⚠️ 予約できませんでした（3時間は同じ枠に再挑戦しません）\n・{label(cand)}\n{LAST_BOOK_MSG}")
                print("自動予約: 失敗")
            save_json(FAIL_FILE, failed)

        # 同じ日に、もっと早い時間の空きがあれば入れ替える（このチェックで他に何もしなかったときだけ）
        if cand0 is None:
            pair = None
            for sl in slots:
                if slot_key(sl) in failed or days_ahead(sl, today) < AUTO_MIN_DAYS:
                    continue
                if datetime.fromisoformat(sl["date"]).date().weekday() < 5 and int(sl["period"]) >= 10:
                    continue
                h = next((h for h in have if h["date"] == sl["date"] and int(sl["period"]) < int(h["period"])
                          and days_ahead(h, today) >= 2), None)
                if h:
                    pair = (sl, h)
                    break
            if pair:
                want, give = pair
                time.sleep(2)
                res = swap(session, list_resp, want, give)
                if res == "ok":
                    booked = want
                    have = [x for x in have if x is not give] + [want]
                    notify(f"⏫ 同じ日の早い時間に入れ替えました\n・取った: {label(want)}\n・取り消した: {label(give)}")
                elif res == "rebooked":
                    failed[slot_key(want)] = time.time()
                    notify(f"⚠️ 早い時間に入れ替えられませんでした（元の予約は取り直しました）\n・狙った枠: {label(want)}")
                elif res == "lost":
                    notify(f"🚨 入れ替えに失敗して、元の予約も取り直せませんでした\n・消えた予約: {label(give)}\n予約サイトを確認してください")
                    save_json(FAIL_FILE, failed)
                    raise SiteChanged("入れ替えの失敗で止めました")
                else:
                    failed[slot_key(want)] = time.time()
                    notify(f"⚠️ 取り消しができなかったので入れ替えはやめました\n・狙った枠: {label(want)}")
                print("同日の早い時間へ: " + res)
                save_json(FAIL_FILE, failed)
        slots = [s for s in slots if s is not booked]

    seen = set(load_json(STATE_FILE, []))
    new_slots = [s for s in slots if slot_key(s) not in seen]

    notified = True
    if new_slots:
        today = datetime.now(JST).date()
        ask = [s for s in new_slots if needs_approval(s, have, today)]
        rest = [s for s in new_slots if s not in ask]
        msg = []
        if ask:
            msg.append("🙋 3日以内の空きです。予約するならリンクを押して承認してください（予約が上限なら、いちばん遅い予約と入れ替えます）")
            msg += [f"・{label(s)}\n  {approve_link(s)}" for s in ask[:10]]
        if rest:
            msg.append("🚗 空きが出ました")
            msg += [f"・{label(s)}" for s in rest[:20]]
            msg.append(TARGET_URL)
        notified = notify("\n".join(msg))
        print(f"新しい空き: {len(new_slots)}件 → " + ("通知済み" if notified else "通知失敗（次回また通知）"))
    else:
        print("新しい空きなし")

    # 今ある空きだけ覚えておく（埋まった枠は忘れる）
    # 通知に失敗した枠は覚えない → 次回もう一度通知される
    keep = [s for s in slots if notified or slot_key(s) in seen]
    save_json(STATE_FILE, [slot_key(s) for s in keep])
    update_calendar(have)
    try:
        kako_check(session, have)
    except Exception as e:  # 仮効のチェックで失敗しても、技能の予約には影響させない
        print(f"仮効: エラー {type(e).__name__}")


def main():
    # テスト通知モード（サイトには一切アクセスしない）
    if env("TEST_NOTIFY") == "true":
        ok = notify("✅ slot-watcher テスト通知です")
        print("テスト通知: " + ("成功" if ok else "失敗"))
        return 0 if ok else 1

    # 設定チェック（足りなければサイトにアクセスしない）
    missing = [n for n, v in [("TARGET_URL", TARGET_URL), ("LOGIN_ID", LOGIN_ID),
                              ("LOGIN_PASSWORD", LOGIN_PASSWORD), ("DISCORD_WEBHOOK_URL", WEBHOOK_URL)] if not v]
    if missing:
        print("設定が足りないのでスキップ: " + ", ".join(missing))
        return 0

    # 停止中の目印（再開ボタンで解除）
    if RESUME:
        write_stop(None)
        save_json(ERROR_FILE, {"count": 0})
        notify("▶ slot-watcherを再開しました")
        print("再開")
    else:
        reason = read_stop()
        if reason:
            print("停止中なのでスキップ")
            return 0

    if TARGET_DATES_RAW:
        try:
            parse_dates(TARGET_DATES_RAW)
        except (ValueError, TypeError):
            notify("⛔ TARGET_DATES の書き方が間違っているので停止しました。\n"
                   "例: 12/12, 12/13, 12/20~12/27")
            print("TARGET_DATES の形式エラー → 停止")
            return stop("TARGET_DATESの書き方が間違っている")

    if RESUME and LOGINFAIL_FILE.exists():
        LOGINFAIL_FILE.unlink()
    lf = load_json(LOGINFAIL_FILE, {})
    if lf and time.time() - lf.get("t", 0) < 30 * 60 and not APPROVE:
        print("ログインがはじかれた直後なので休み中 → スキップ")
        return 0

    if in_maintenance(datetime.now(JST)):
        if APPROVE:
            notify("⏸ 予約サイトが止まっている時間なので、承認した予約はできませんでした。時間をおいてもう一度リンクを押してください")
        print("サーバー停止時間なのでスキップ")
        return 0

    if APPROVE:
        try:
            run_approved()
            return 0
        except LoginFailed:
            notify("⛔ ログインに失敗しました（承認の予約）。パスワードを確認してください" + "\n設定ページの「再開」ボタンで再開できます。")
            return stop("ログイン失敗（パスワード違い）")
        except Exception as e:
            notify(f"⚠️ 承認の予約中にエラー: {type(e).__name__}")
            return 1

    if MODE not in ("notify", "auto"):
        print("MODEは notify か auto")
        return 2

    # 間隔を5〜10分のランダムにする（Actionsは5分おきに起動し、時間が来ていなければ何もしない）
    now = time.time()
    schedule = load_json(SCHEDULE_FILE, {"next": 0})
    if env("FORCE_CHECK") != "true" and now < schedule.get("next", 0):
        wait = int((schedule["next"] - now) // 60) + 1
        print(f"次のチェックまで約{wait}分 → スキップ")
        return 0
    # Actionsの起動は5分刻みなので、5・10分から同じ確率で選ぶ
    # （少し早めに「時間が来た」扱いにして、次の起動で確実にチェックされるようにする）
    interval = random.choice(range(MIN_INTERVAL_MIN, MAX_INTERVAL_MIN + 1, 5)) * 60
    save_json(SCHEDULE_FILE, {"next": now + interval - 60})
    time.sleep(random.uniform(0, 15))  # 毎回ぴったりの時刻にならないように少しずらす（速さ優先で最大15秒）

    errors = load_json(ERROR_FILE, {"count": 0})

    try:
        run_check()
        save_json(ERROR_FILE, {"count": 0})
        if LOGINFAIL_FILE.exists():
            LOGINFAIL_FILE.unlink()
        return 0

    except LoginFailed as e:
        # サイトがたまに一瞬だけ「不正です。3」を返すので、1回目は30分休んで様子を見る。
        # 休んだあとも続けてはじかれたら停止する（ロック防止のため、続けて2回まで）
        lf = load_json(LOGINFAIL_FILE, {})
        if not lf or now - lf.get("t", 0) > 6 * 3600:
            save_json(LOGINFAIL_FILE, {"t": now})
            notify("⚠️ ログインが1回はじかれました（サイトの一時的な不調っぽい）。30分休んでから1回だけ試します。")
            print("ログイン失敗1回目 → 30分休む")
            return 0
        if LOGINFAIL_FILE.exists():
            LOGINFAIL_FILE.unlink()
        notify("⛔ ログインに失敗したので停止しました（IDかパスワードが違うと言われました）。\n"
               f"サイトの表示: {e}\n"
               "パスワードを確認してから、設定ページの「再開」ボタンで再開してください。")
        print("ログイン失敗 → 停止")
        return stop("ログイン失敗（パスワード違い）")

    except SiteChanged as e:
        notify(f"⛔ 予約サイトの画面が想定と違うので停止しました。\n{redact(str(e))}\n設定ページの「再開」ボタンで再開できます。")
        print("画面の作りが想定外 → 停止")
        return stop("画面の作りが想定と違う")

    except Exception as e:  # 通信エラーや、パスワード違い以外でログインできなかったときなど
        errors["count"] += 1
        save_json(ERROR_FILE, errors)
        print(f"エラー（{errors['count']}回連続）: {type(e).__name__}")  # 種類だけ
        if errors["count"] >= MAX_CONSECUTIVE_ERRORS:
            notify(f"⛔ エラーが{MAX_CONSECUTIVE_ERRORS}回続いたので停止しました。\n"
                   f"最後のエラー: {type(e).__name__}: {redact(str(e))[:300]}\n設定ページの「再開」ボタンで再開できます。")
            save_json(ERROR_FILE, {"count": 0})
            return stop(f"エラーが{MAX_CONSECUTIVE_ERRORS}回続いた")
        return 0  # 1回だけの一時エラーは失敗扱いにしない（GitHubから失敗メールが来ないように）


if __name__ == "__main__":
    print(f"実行: {datetime.now(JST):%Y-%m-%d %H:%M} JST")
    sys.exit(main())
