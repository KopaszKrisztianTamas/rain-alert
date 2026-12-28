import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

# --- Konfiguráció ---
LATITUDE = os.environ.get("LATITUDE", "")
LONGITUDE = os.environ.get("LONGITUDE", "")
TIMEZONE = ZoneInfo("Europe/Budapest")
API_URL = "https://api.open-meteo.com/v1/forecast"

MAX_TRIES = 3
API_TIMEOUT_SEC = 6
WAIT_BETWEEN_TRIES_SEC = 10
MAX_RETRY_AFTER_SEC = 60
TELEGRAM_TIMEOUT_SEC = 10
TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_UPDATES_LIMIT = 100

ONE_HOUR_SEC = 3600
CONSECUTIVE_THRESHOLD = 3

STATE_FILE = Path("state.json")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
FORCE_RUN = os.environ.get("FORCE_RUN", "").lower() == "true"
DRY_RUN = os.environ.get("DRY_RUN", "").lower() == "true"

RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
SERVER_URL = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "")
RUN_URL = (
    f"{SERVER_URL}/{REPOSITORY}/actions/runs/{RUN_ID}"
    if REPOSITORY and RUN_ID != "local"
    else "n/a"
)

LEGACY_STATE_KEYS = ("lastEmailStatus", "lastEmailAt", "lastEmailError")
NON_RETRYABLE_HTTP_CODES = {400, 401, 403, 404}
STATUS_DROP_HTTP_CODES = {400, 404}
HTML_PARSE_ERROR_HINTS = ("parse entities", "can't parse")

RAIN_MATRIX_LEGEND = "⬜ 0  ▫️ <0.02  🟦 0.02–0.29  🌦️ 0.3–1.49  🌧️ 1.5–2.99  ⛈️ ≥3.0 mm"


class TelegramSendError(RuntimeError):
    """Külön kivétel Telegram-hibákra, hogy ne próbáljuk újra ugyanazon a csatornán az Error Handlert."""

    def __init__(
        self,
        message: str,
        retryable: bool = True,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


def mask_secret(text: str) -> str:
    if not TELEGRAM_BOT_TOKEN:
        return text
    masked = text.replace(TELEGRAM_BOT_TOKEN, "***")
    encoded_token = urllib.parse.quote(TELEGRAM_BOT_TOKEN, safe="")
    if encoded_token != TELEGRAM_BOT_TOKEN:
        masked = masked.replace(encoded_token, "***")
    return masked


def strip_html_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def is_valid_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_valid_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def safe_float(value: object, default: float = 0.0) -> float:
    if is_valid_number(value):
        return float(value)
    try:
        parsed = float(value)  # type: ignore[arg-type]
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def parse_retry_after_payload(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    params = payload.get("parameters")
    if not isinstance(params, dict):
        return None
    retry_after = params.get("retry_after")
    if is_valid_number(retry_after) and retry_after > 0:
        return min(int(math.ceil(retry_after)), MAX_RETRY_AFTER_SEC)
    return None


def parse_retry_after(error_body: str) -> int | None:
    try:
        return parse_retry_after_payload(json.loads(error_body))
    except Exception:
        return None


def describe_15min_rain(mm: float) -> str:
    if mm <= 0.0:
        return "nincs csapadék"
    if mm >= 3.0:
        return "felhőszakadás / viharos eső"
    if mm >= 1.5:
        return "erős eső / intenzív zápor"
    if mm >= 0.3:
        return "mérsékelt, áztató eső"
    return "szemerkélő / gyenge eső"


def describe_total_window_rain(mm: float) -> str:
    if mm <= 0.0:
        return "nincs csapadék"
    if mm >= 12.0:
        return "felhőszakadás / viharos eső"
    if mm >= 6.0:
        return "erős eső / intenzív zápor"
    if mm >= 1.0:
        return "mérsékelt, áztató eső"
    return "szemerkélő / gyenge eső"


def rain_slot_icon(mm: float) -> str:
    if mm <= 0.0:
        return "⬜"
    if mm >= 3.0:
        return "⛈️"
    if mm >= 1.5:
        return "🌧️"
    if mm >= 0.3:
        return "🌦️"
    if mm >= 0.02:
        return "🟦"
    return "▫️"


def alert_level_icon(level: int) -> str:
    if level >= 3:
        return "⛈️"
    if level == 2:
        return "🌧️"
    if level == 1:
        return "🌦️"
    return "☀️"


def format_rain_matrix(series: list[tuple[str, float]]) -> str:
    """Egyoszlopos, időrendi 15 perces csapadékmátrix (emoji a sor végén a biztos igazításért)."""
    if not series:
        return "—"
    rows = []
    for t_iso, val in series:
        hhmm = format_api_time_short(t_iso)
        display_val = round_half_up(val, 2)
        rows.append(f"{hhmm}  {display_val:5.2f} mm  {rain_slot_icon(display_val)}")
    return "\n".join(rows)


def format_iso_short(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            dt = dt.astimezone(TIMEZONE)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return value


def format_epoch_short(value: object) -> str:
    if not is_valid_number(value):
        return "—"
    try:
        return datetime.fromtimestamp(float(value), tz=TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "—"


def format_api_time_short(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    return value.split("T", maxsplit=1)[1][:5] if "T" in value else value


def validate_config() -> None:
    missing = [
        name
        for name, val in (
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
        )
        if not val
    ]
    if missing:
        msg = f"Hiányzó kötelező környezeti változó(k): {', '.join(missing)}"
        if DRY_RUN:
            print(f"[DRY_RUN FIGYELMEZTETÉS] {msg}")
            return
        raise RuntimeError(msg)

    if any(ch.isspace() for ch in TELEGRAM_BOT_TOKEN) or any(ch.isspace() for ch in TELEGRAM_CHAT_ID):
        msg = "A TELEGRAM_BOT_TOKEN vagy a TELEGRAM_CHAT_ID szóközt tartalmaz – másold be szóközök nélkül!"
        if DRY_RUN:
            print(f"[DRY_RUN FIGYELMEZTETÉS] {msg}")
            return
        raise RuntimeError(msg)


def round_half_up(value: float, digits: int = 0) -> float:
    quant = Decimal("1") if digits == 0 else Decimal(f"1e-{digits}")
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))


def default_state() -> dict:
    return {
        "state": "OK",
        "consecutiveFailures": 0,
        "consecutiveSuccesses": 0,
        "lastAlertSentAt": None,
        "errorHandlerState": "OK",
        "errorHandlerFailures": 0,
        "lastErrorAt": None,
        "lastTelegramStatus": None,
        "lastTelegramAt": None,
        "lastTelegramError": None,
        "lastTelegramUpdateId": None,
        "lastForecastAt": None,
        "lastForecast": None,
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return default_state()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("A state.json gyökéreleme nem JSON objektum.")
        cleaned = {k: v for k, v in data.items() if k not in LEGACY_STATE_KEYS}
        return {**default_state(), **cleaned}
    except Exception as exc:
        raise RuntimeError(f"Sérült vagy olvashatatlan state.json: {exc}") from exc


def save_state(state: dict) -> None:
    if DRY_RUN:
        print(f"[DRY_RUN] state.json nem lett mentve: {json.dumps(state, ensure_ascii=False)}")
        return
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def send_telegram(
    subject: str,
    body: str,
    state: dict | None = None,
    parse_mode: str | None = None,
) -> None:
    text = f"{subject}\n\n{body}" if subject else body
    effective_parse_mode = parse_mode

    if len(text) > TELEGRAM_MAX_MESSAGE_LEN:
        if effective_parse_mode == "HTML":
            text = strip_html_tags(text)
            effective_parse_mode = None
        if len(text) > TELEGRAM_MAX_MESSAGE_LEN:
            text = text[: TELEGRAM_MAX_MESSAGE_LEN - 3] + "..."

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    body_obj: dict[str, str] = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
    }
    if effective_parse_mode:
        body_obj["parse_mode"] = effective_parse_mode
    payload = json.dumps(body_obj).encode("utf-8")

    if DRY_RUN:
        print(
            f"[DRY_RUN] Telegram üzenet kihagyva (parse_mode={effective_parse_mode}, payload: {len(payload)} bájt).\n"
            f"  Szöveg:\n{text}"
        )
        return

    last_err_text = "ismeretlen hiba"
    attempts_used = 0
    retryable = True
    last_status_code: int | None = None

    for attempt in range(1, MAX_TRIES + 1):
        attempts_used = attempt
        last_status_code = None
        retryable = True
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=TELEGRAM_TIMEOUT_SEC) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(resp_data, dict):
                    raise RuntimeError("A Telegram válasz nem JSON objektum.")
                if not resp_data.get("ok"):
                    raw_code = resp_data.get("error_code")
                    if is_valid_int(raw_code):
                        last_status_code = raw_code
                    last_err_text = mask_secret(f"Telegram API hiba: {resp_data}")
                    if last_status_code in NON_RETRYABLE_HTTP_CODES:
                        retryable = False
                        break
                    if attempt < MAX_TRIES:
                        wait_sec = WAIT_BETWEEN_TRIES_SEC
                        if last_status_code == 429:
                            retry_after = parse_retry_after_payload(resp_data)
                            if retry_after is not None:
                                wait_sec = retry_after
                        print(
                            f"Telegram próba #{attempt} sikertelen ({last_err_text}), "
                            f"újrapróbálkozás {wait_sec} mp múlva..."
                        )
                        time.sleep(wait_sec)
                    continue
            if state is not None:
                state["lastTelegramStatus"] = "OK"
                state["lastTelegramAt"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
                state["lastTelegramError"] = None
            return
        except urllib.error.HTTPError as http_exc:
            last_status_code = http_exc.code
            detail = ""
            try:
                detail = http_exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raw_msg = f"HTTP {http_exc.code} {http_exc.reason}" + (f" – {detail}" if detail else "")
            last_err_text = mask_secret(raw_msg)
            if http_exc.code in NON_RETRYABLE_HTTP_CODES:
                retryable = False
                break
            if attempt < MAX_TRIES:
                wait_sec = WAIT_BETWEEN_TRIES_SEC
                if http_exc.code == 429:
                    retry_after = parse_retry_after(detail)
                    if retry_after is not None:
                        wait_sec = retry_after
                print(
                    f"Telegram próba #{attempt} sikertelen ({last_err_text}), "
                    f"újrapróbálkozás {wait_sec} mp múlva..."
                )
                time.sleep(wait_sec)
        except Exception as exc:
            last_err_text = mask_secret(str(exc))
            if attempt < MAX_TRIES:
                print(
                    f"Telegram próba #{attempt} sikertelen ({last_err_text}), "
                    f"újrapróbálkozás {WAIT_BETWEEN_TRIES_SEC} mp múlva..."
                )
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    err_text = f"Telegram küldési hiba ({attempts_used} próba után): {last_err_text}"
    if state is not None:
        state["lastTelegramStatus"] = "ERROR"
        state["lastTelegramAt"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
        state["lastTelegramError"] = last_err_text

    raise TelegramSendError(err_text, retryable=retryable, status_code=last_status_code)


def is_html_parse_error(message: str) -> bool:
    lowered = message.lower()
    return any(hint in lowered for hint in HTML_PARSE_ERROR_HINTS)


def send_telegram_html_with_fallback(html_text: str, state: dict | None = None) -> None:
    """HTML formázású üzenetet küld; HTML-entitás 400-as hiba esetén újrapróbálja sima szövegként."""
    try:
        send_telegram("", html_text, state=state, parse_mode="HTML")
    except TelegramSendError as tg_exc:
        if tg_exc.status_code == 400 and is_html_parse_error(str(tg_exc)):
            print(f"HTML formázási hiba ({tg_exc}), újrapróbálás sima szövegként...")
            send_telegram("", strip_html_tags(html_text), state=state, parse_mode=None)
            return
        raise


def matches_bot_command(text: str, cmd: str) -> bool:
    raw = text.strip().lower()
    if raw in (cmd, f"/{cmd}"):
        return True
    prefix = f"/{cmd}@"
    if raw.startswith(prefix):
        parts = raw.split("@", maxsplit=1)
        return len(parts) == 2 and bool(parts[1]) and not any(ch.isspace() for ch in parts[1])
    return False


def poll_telegram_commands(state: dict) -> tuple[bool, bool, int | None, bool]:
    """Lekéri az új Telegram üzeneteket.

    Visszaad: (status_requested, forecast_requested, new_update_id, state_changed).
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False, False, None, False
    if DRY_RUN:
        print("[DRY_RUN] Telegram getUpdates ellenőrzés kihagyva.")
        return False, False, None, False

    params: dict[str, str | int] = {
        "timeout": 0,
        "limit": TELEGRAM_UPDATES_LIMIT,
    }
    last_update_id = state.get("lastTelegramUpdateId")
    if is_valid_int(last_update_id):
        params["offset"] = last_update_id + 1

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates?{urllib.parse.urlencode(params)}"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=TELEGRAM_TIMEOUT_SEC) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict) or not data.get("ok"):
            print(f"Telegram getUpdates API hiba: {mask_secret(str(data))}")
            return False, False, None, False
    except Exception as exc:
        print(f"Telegram getUpdates hiba (nem végzetes): {mask_secret(str(exc))}")
        return False, False, None, False

    updates = data.get("result") or []
    if not updates:
        return False, False, None, False

    max_update_id = last_update_id if is_valid_int(last_update_id) else -1
    status_requested = False
    forecast_requested = False

    for upd in updates:
        upd_id = upd.get("update_id")
        if is_valid_int(upd_id) and upd_id > max_update_id:
            max_update_id = upd_id

        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if str(chat.get("id", "")) != str(TELEGRAM_CHAT_ID):
            continue

        msg_text = msg.get("text") or ""
        if matches_bot_command(msg_text, "status"):
            status_requested = True
        if matches_bot_command(msg_text, "forecast"):
            forecast_requested = True

    new_update_id = max_update_id if max_update_id >= 0 and max_update_id != last_update_id else None
    if not status_requested and not forecast_requested and new_update_id is not None:
        state["lastTelegramUpdateId"] = new_update_id
        return False, False, new_update_id, True

    return status_requested, forecast_requested, new_update_id, False


def build_alert_report_html(
    analysis: dict,
    series: list[tuple[str, float]],
    fetched_at_iso: str,
) -> str:
    total_w = float(analysis["totalWindow"])
    max_15 = float(analysis["maxPer15min"])
    level = int(analysis.get("rainLevel", 1))
    level_icon = alert_level_icon(level)
    rain_start = analysis["rainStartTime"] or analysis["firstTime"]
    start_txt = format_api_time_short(rain_start)

    lines = [
        "🚨 <b>Rain Alert – Esőriasztás</b>",
        f"{level_icon} <b>{html.escape(analysis['rainCategory'])}</b>",
        f"Frissítve: <code>{html.escape(format_iso_short(fetched_at_iso))}</code>",
        "",
        f"<i>{html.escape(analysis['rainAdvice'])}</i>",
        "",
        "━━━━━━━━━━━━━━━━━━",
        "📌 <b>Összefoglaló</b>",
        f"• 2,5 órás összesen: <b>{total_w:.2f} mm</b> ({html.escape(analysis['totalWindowDesc'])})",
        f"• 15 perces csúcs: <b>{max_15:.2f} mm</b> ({html.escape(analysis['maxPer15minDesc'])})",
        f"• Várható esőkezdet: <code>{html.escape(start_txt)}</code>",
        "",
        "━━━━━━━━━━━━━━━━━━",
        "🕒 <b>15 perces esőmátrix (következő 2,5 óra)</b>",
        "<pre>" + html.escape(format_rain_matrix(series)) + "</pre>",
        f"<i>{html.escape(RAIN_MATRIX_LEGEND)}</i>",
        "",
        "⏳ <i>Következő riasztás legkorábban 1 óra múlva.</i>",
    ]
    return "\n".join(lines)


def build_status_report_html(state: dict, now_ts: float) -> str:
    sys_ok = state.get("state", "OK") == "OK" and state.get("errorHandlerState", "OK") == "OK"
    overall_badge = "🟢 <b>RENDSZER OK</b>" if sys_ok else "🔴 <b>HIBAÁLLAPOT</b>"

    lines = [
        "📊 <b>Rain Alert – Státuszjelentés</b>",
        f"Állapot: {overall_badge}",
        f"Lekérve: <code>{html.escape(datetime.fromtimestamp(now_ts, tz=TIMEZONE).strftime('%Y-%m-%d %H:%M:%S'))}</code>",
        "",
        "━━━━━━━━━━━━━━━━━━",
        "🌤 <b>Legutóbbi előrejelzés (Open-Meteo)</b>",
    ]

    last_fc = state.get("lastForecast")
    last_fc_at = state.get("lastForecastAt")
    if isinstance(last_fc, dict):
        is_crit = bool(last_fc.get("critical"))
        total_w = safe_float(last_fc.get("totalWindow", 0.0))
        max_15 = safe_float(last_fc.get("maxPer15min", 0.0))
        if is_crit:
            fc_badge = "🌧️ <b>RIASZTÁSI KÜSZÖB FELETT</b>"
        elif total_w > 0.0 or max_15 >= 0.005:
            fc_badge = "🌦️ <b>Küszöb alatti szitálás</b>"
        else:
            fc_badge = "☀️ <b>Száraz, nincs csapadék</b>"

        rain_start = last_fc.get("rainStartTime")
        start_txt = format_api_time_short(rain_start) if rain_start else "nem várható"

        lines.extend([
            f"• Frissítve: <code>{html.escape(format_iso_short(last_fc_at))}</code>",
            f"• Helyzet: {fc_badge}",
            f"• 2,5 órás összesen: <b>{total_w:.2f} mm</b> ({html.escape(str(last_fc.get('totalWindowDesc', '—')))})",
            f"• 15 perces csúcs: <b>{max_15:.2f} mm</b> ({html.escape(str(last_fc.get('maxPer15minDesc', '—')))})",
            f"• Várható kezdet: <code>{html.escape(start_txt)}</code>",
            f"• Kategória: {html.escape(str(last_fc.get('rainCategory', '—')))}",
            f"• Megjegyzés: <i>{html.escape(str(last_fc.get('rainAdvice', '—')))}</i>",
        ])
    else:
        lines.append("• Még nincs elmentett előrejelzés.")

    last_alert = state.get("lastAlertSentAt")
    if is_valid_number(last_alert):
        elapsed = max(0.0, now_ts - float(last_alert))
        if elapsed < ONE_HOUR_SEC:
            rem_min = int(math.ceil((ONE_HOUR_SEC - elapsed) / 60))
            cooldown_txt = f"⏳ aktív ({rem_min} perc hátra)"
        else:
            cooldown_txt = "✅ lejárt (küldhet újat)"
        last_alert_txt = format_epoch_short(last_alert)
    else:
        last_alert_txt = "még nem volt"
        cooldown_txt = "✅ kész"

    tg_status = state.get("lastTelegramStatus") or "—"
    tg_icon = "🟢" if tg_status == "OK" else ("🔴" if tg_status == "ERROR" else "⚪")
    tg_err = state.get("lastTelegramError")

    api_state = state.get("state", "OK")
    api_icon = "🟢" if api_state == "OK" else "🔴"
    eh_state = state.get("errorHandlerState", "OK")
    eh_icon = "🟢" if eh_state == "OK" else "🔴"

    lines.extend([
        "",
        "━━━━━━━━━━━━━━━━━━",
        "🔔 <b>Riasztás & Cooldown</b>",
        f"• Utolsó esőriasztás: <code>{html.escape(last_alert_txt)}</code>",
        f"• 1 órás cooldown: {cooldown_txt}",
        "",
        "━━━━━━━━━━━━━━━━━━",
        "🛠️ <b>Diagnosztika</b>",
        f"• Open-Meteo API: {api_icon} <b>{html.escape(str(api_state))}</b> "
        f"(hiba: {state.get('consecutiveFailures', 0)}, ok: {state.get('consecutiveSuccesses', 0)})",
        f"• Error Handler: {eh_icon} <b>{html.escape(str(eh_state))}</b> "
        f"(hiba: {state.get('errorHandlerFailures', 0)})",
        f"• Utolsó riasztási TG: {tg_icon} <b>{html.escape(str(tg_status))}</b> "
        f"(<code>{html.escape(format_iso_short(state.get('lastTelegramAt')))}</code>)",
    ])
    if tg_err:
        short_err = str(tg_err)[:300] + ("..." if len(str(tg_err)) > 300 else "")
        lines.append(f"• Utolsó TG hiba: <code>{html.escape(short_err)}</code>")

    return "\n".join(lines)


def build_forecast_report_html(
    analysis: dict,
    series: list[tuple[str, float]],
    fetched_at_iso: str,
    on_demand_outside_window: bool = False,
) -> str:
    is_crit = bool(analysis["critical"])
    total_w = float(analysis["totalWindow"])
    max_15 = float(analysis["maxPer15min"])

    if is_crit:
        banner = f"{alert_level_icon(int(analysis.get('rainLevel', 1)))} <b>{html.escape(analysis['rainCategory'])}</b>"
    elif total_w > 0.0 or max_15 >= 0.005:
        banner = "🌦️ <b>Minimális, küszöb alatti csapadék</b>"
    else:
        banner = "☀️ <b>Száraz, nem várható eső</b>"

    rain_start = analysis["rainStartTime"]
    start_txt = format_api_time_short(rain_start) if rain_start else "nem várható"

    lines = [
        "📡 <b>Rain Alert – Aktuális előrejelzés (Open-Meteo)</b>",
        f"Friss lekérés: <code>{html.escape(format_iso_short(fetched_at_iso))}</code>",
    ]
    if on_demand_outside_window:
        lines.append("<i>(Riasztási időablakon kívüli, azonnali kérés)</i>")

    lines.extend([
        "",
        banner,
        f"<i>{html.escape(analysis['rainAdvice'])}</i>",
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"• 2,5 órás összesen: <b>{total_w:.2f} mm</b> ({html.escape(analysis['totalWindowDesc'])})",
        f"• 15 perces csúcs: <b>{max_15:.2f} mm</b> ({html.escape(analysis['maxPer15minDesc'])})",
        f"• Várható esőkezdet: <code>{html.escape(start_txt)}</code>",
        "",
        "🕒 <b>15 perces esőmátrix (következő 2,5 óra):</b>",
        "<pre>" + html.escape(format_rain_matrix(series)) + "</pre>",
        f"<i>{html.escape(RAIN_MATRIX_LEGEND)}</i>",
    ])

    return "\n".join(lines)


def send_command_replies(
    state: dict,
    status_requested: bool,
    forecast_requested: bool,
    new_update_id: int | None,
    now_ts: float,
    telegram_failed: bool = False,
    fresh_analysis: dict | None = None,
    fresh_series: list[tuple[str, float]] | None = None,
    fresh_fetched_at: str | None = None,
    outside_window: bool = False,
) -> bool:
    """Elküldi a kért status és/vagy forecast válaszokat a riasztási státuszmezők felülírása nélkül."""
    if not status_requested and not forecast_requested:
        return False
    if telegram_failed:
        print("Parancsválasz kihagyva: ebben a futásban már elbukott egy Telegram küldés.")
        return False

    any_retryable_fail = False

    if status_requested:
        report_html = build_status_report_html(state, now_ts)
        try:
            send_telegram_html_with_fallback(report_html)
            print("Status válasz elküldve Telegramon.")
        except TelegramSendError as tg_exc:
            if tg_exc.status_code in STATUS_DROP_HTTP_CODES:
                print(f"Status válasz végleges kéréshibával elbukott ({tg_exc}).")
            else:
                any_retryable_fail = True
                print(f"Status válasz küldése sikertelen (átmeneti hiba, többi válasz kihagyva): {tg_exc}")

    if forecast_requested and not any_retryable_fail:
        if fresh_analysis is not None and fresh_series is not None and fresh_fetched_at is not None:
            fc_html = build_forecast_report_html(
                fresh_analysis,
                fresh_series,
                fresh_fetched_at,
                on_demand_outside_window=outside_window,
            )
            try:
                send_telegram_html_with_fallback(fc_html)
                print("Forecast válasz elküldve Telegramon.")
            except TelegramSendError as tg_exc:
                if tg_exc.status_code in STATUS_DROP_HTTP_CODES:
                    print(f"Forecast válasz végleges kéréshibával elbukott ({tg_exc}).")
                else:
                    any_retryable_fail = True
                    print(f"Forecast válasz küldése sikertelen: {tg_exc}")
        else:
            msg = (
                "⚠️ <b>Rain Alert – Előrejelzés nem elérhető</b>\n\n"
                "Az Open-Meteo API lekérdezése ebben a futásban nem sikerült. "
                "A legutóbbi sikeres adatot a <code>status</code> paranccsal tudod megnézni."
            )
            try:
                send_telegram_html_with_fallback(msg)
                print("Forecast hibaüzenet elküldve Telegramon.")
            except TelegramSendError as tg_exc:
                if tg_exc.status_code in STATUS_DROP_HTTP_CODES:
                    print(f"Forecast hibaüzenet végleges kéréshibával elbukott ({tg_exc}).")
                else:
                    any_retryable_fail = True
                    print(f"Forecast hibaüzenet küldése sikertelen: {tg_exc}")

    if new_update_id is not None and not any_retryable_fail:
        state["lastTelegramUpdateId"] = new_update_id
        return True
    return False


def fetch_forecast() -> dict:
    params = urllib.parse.urlencode({
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "minutely_15": "precipitation",
        "forecast_minutely_15": "10",
        "timezone": "Europe/Budapest",
    })
    url = f"{API_URL}?{params}"
    last_err = None
    attempts_used = 0

    for attempt in range(1, MAX_TRIES + 1):
        attempts_used = attempt
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rain-alert-python/3.4"})
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_SEC) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, dict):
                    raise RuntimeError("Az Open-Meteo válasz nem JSON objektum.")
                return data
        except urllib.error.HTTPError as http_exc:
            last_err = f"HTTP {http_exc.code} {http_exc.reason}"
            if http_exc.code in NON_RETRYABLE_HTTP_CODES:
                break
            if attempt < MAX_TRIES:
                time.sleep(WAIT_BETWEEN_TRIES_SEC)
        except Exception as err:
            last_err = err
            if attempt < MAX_TRIES:
                time.sleep(WAIT_BETWEEN_TRIES_SEC)

    raise RuntimeError(
        f"Open-Meteo API lekérdezés sikertelen ({attempts_used} próba után): {last_err}"
    )


def analyze_rain(data: dict) -> tuple[dict, list[tuple[str, float]]]:
    minutely = data.get("minutely_15") or {}
    raw_precip = minutely.get("precipitation") or []
    times = minutely.get("time") or []

    if not times:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz időbélyeget.")

    if len(times) != len(raw_precip):
        print(
            f"[FIGYELMEZTETÉS] Open-Meteo lista-eltérés: "
            f"times={len(times)}, precipitation={len(raw_precip)}."
        )

    valid_pairs: list[tuple[str, float]] = []
    for t, p in zip(times, raw_precip):
        if p is None:
            continue
        val = float(p)
        if math.isfinite(val):
            valid_pairs.append((t, max(0.0, val)))

    if not valid_pairs:
        raise RuntimeError("Az Open-Meteo válasz nem tartalmaz érvényes csapadékadatot.")

    first_time = valid_pairs[0][0]
    precip = [val for _, val in valid_pairs]

    max_per_15min = max(precip)
    total_raw = sum(precip)
    total_window = round_half_up(total_raw, 2)
    total_for_level = round_half_up(total_raw, 1)
    critical = max_per_15min >= 0.02 or total_window >= 0.2

    has_visible_rain = total_window > 0.0 or max_per_15min >= 0.005
    if has_visible_rain:
        rain_start_time = next(
            (t for t, val in valid_pairs if val >= 0.02),
            next(
                (t for t, val in valid_pairs if val >= 0.005),
                next((t for t, val in valid_pairs if val > 0.0), None),
            ),
        )
    else:
        rain_start_time = None

    if not critical:
        level = 0
        category = "Nincs riasztási fokozat"
        if has_visible_rain:
            advice = "Csak minimális, riasztási küszöb alatti csapadék várható."
        else:
            advice = "Nincs várható csapadék a következő 2,5 órában."
    elif max_per_15min >= 3 or total_for_level >= 12:
        level = 3
        category = "3. fokozat - Felhőszakadás / viharos eső"
        advice = (
            "FIGYELEM: Felhőszakadás-szerű, viharos eső várható 2,5 órán belül – "
            "a futás hamarosan VESZÉLYESSÉ válik az esőben!"
        )
    elif max_per_15min >= 1.5 or total_for_level >= 6:
        level = 2
        category = "2. fokozat - Erős eső / intenzív zápor"
        advice = (
            "Erős, intenzív esőzés érkezik 2,5 órán belül – "
            "indulj el futni azonnal mert később már csak DURVA esőben lehet!"
        )
    else:
        level = 1
        category = "1. fokozat - Mérsékelt, áztató eső"
        advice = (
            "Mérsékelt eső közeleg 2,5 órán belül – "
            "indulj el futni azonnal mert később már csak ENYHE esőben lehet!"
        )

    analysis = {
        "critical": critical,
        "maxPer15min": max_per_15min,
        "maxPer15minDesc": describe_15min_rain(max_per_15min if has_visible_rain else 0.0),
        "totalWindow": total_window,
        "totalWindowDesc": describe_total_window_rain(total_window),
        "firstTime": first_time,
        "rainStartTime": rain_start_time,
        "rainLevel": level,
        "rainCategory": category,
        "rainAdvice": advice,
    }
    return analysis, valid_pairs


def in_schedule_window(now_local: datetime) -> bool:
    """Budapest idő szerint 08:58–18:15 (óraeltolódás és indulási késés elleni ráhagyással)."""
    minutes_since_midnight = now_local.hour * 60 + now_local.minute
    return (8 * 60 + 58) <= minutes_since_midnight <= (18 * 60 + 15)


def handle_api_failure(state: dict, error_message: str) -> None:
    """API-hiba ág: ERROR állapotban már nem küld új értesítést."""
    state["consecutiveSuccesses"] = 0
    if state.get("state", "OK") == "ERROR":
        return

    failures = int(state.get("consecutiveFailures", 0)) + 1
    state["consecutiveFailures"] = failures

    if failures >= CONSECUTIVE_THRESHOLD:
        safe_err = mask_secret(error_message)
        subject = "Hiba a(z) Rain Alert futása közben"
        body = (
            f"Az időjárás-előrejelzés lekérdezése {failures} egymást követő "
            "futáson át sikertelen (kb. 30 perc kiesés).\n\n"
            f"Utolsó hibaüzenet: {safe_err}\n\n"
            "Amíg a hiba tart, nem küldök újabb értesítést; helyreálláskor jelzem."
        )
        send_telegram(subject, body, state)
        state["state"] = "ERROR"
        print("Leállás-értesítő Telegram üzenet elküldve.")


def handle_api_success(state: dict) -> bool:
    """Az eredeti n8n Track Success State logikája. True-t ad vissza, ha helyreállás-értesítőt kell küldeni."""
    state["consecutiveFailures"] = 0
    if state.get("state", "OK") == "ERROR":
        next_successes = int(state.get("consecutiveSuccesses", 0)) + 1
        if next_successes >= CONSECUTIVE_THRESHOLD:
            return True
        state["consecutiveSuccesses"] = next_successes
    else:
        state["consecutiveSuccesses"] = 0
    return False


def reset_runtime_error_state(state: dict) -> None:
    state["errorHandlerState"] = "OK"
    state["errorHandlerFailures"] = 0


def handle_runtime_error(state: dict, last_step: str, error_message: str, now_ts: float) -> None:
    """Error Handler ág: ERROR állapotban egy óráig nem küld újabb üzenetet, utána emlékeztetőként újraaktiválódik."""
    last_err = state.get("lastErrorAt")
    if is_valid_number(last_err) and (now_ts - float(last_err)) > ONE_HOUR_SEC:
        state["errorHandlerState"] = "OK"
        state["errorHandlerFailures"] = 0

    if state.get("errorHandlerState", "OK") == "ERROR":
        return

    state["lastErrorAt"] = now_ts
    failures = min(int(state.get("errorHandlerFailures", 0)) + 1, CONSECUTIVE_THRESHOLD)
    state["errorHandlerFailures"] = failures

    if failures >= CONSECUTIVE_THRESHOLD:
        safe_err = mask_secret(error_message)
        subject = "Hiba a(z) Rain Alert futása közben"
        body = (
            'A(z) "Rain Alert" munkafolyamat futása hibával leállt.\n\n'
            f"Hibaüzenet: {safe_err}\n"
            f"Utolsó lefutott csomópont: {last_step}\n"
            f"Futás azonosítója: {RUN_ID}\n"
            f"Futás megnyitása: {RUN_URL}"
        )
        send_telegram(subject, body, state)
        state["errorHandlerState"] = "ERROR"
        print("Error Handler Telegram értesítő elküldve.")


def main() -> None:
    now_local = datetime.now(TIMEZONE)

    validate_config()
    state = load_state()

    status_requested, forecast_requested, new_update_id, commands_changed = poll_telegram_commands(state)
    telegram_failed = False

    # Riasztási időablakon kívül: csak akkor kérdezünk le időjárást, ha 'forecast' parancs érkezett.
    if not FORCE_RUN and not in_schedule_window(now_local):
        fresh_analysis = None
        fresh_series = None
        fresh_fetched_at = None
        if forecast_requested:
            try:
                forecast = fetch_forecast()
                fresh_analysis, fresh_series = analyze_rain(forecast)
                fresh_fetched_at = datetime.now(TIMEZONE).isoformat(timespec="seconds")
                state["lastForecastAt"] = fresh_fetched_at
                state["lastForecast"] = dict(fresh_analysis)
            except Exception as api_exc:
                print(f"Időablakon kívüli forecast lekérdezés sikertelen: {mask_secret(str(api_exc))}")

        replied = send_command_replies(
            state,
            status_requested=status_requested,
            forecast_requested=forecast_requested,
            new_update_id=new_update_id,
            now_ts=time.time(),
            telegram_failed=telegram_failed,
            fresh_analysis=fresh_analysis,
            fresh_series=fresh_series,
            fresh_fetched_at=fresh_fetched_at,
            outside_window=True,
        )
        if commands_changed or replied or fresh_analysis is not None:
            save_state(state)
        print(f"Időablakon kívül ({now_local.strftime('%H:%M')} Europe/Budapest), kilépés.")
        return

    try:
        forecast = fetch_forecast()
    except Exception as api_exc:
        safe_api_err = mask_secret(str(api_exc))
        print(f"Open-Meteo API hiba: {safe_api_err}")
        try:
            handle_api_failure(state, safe_api_err)
        except TelegramSendError as tg_exc:
            telegram_failed = True
            print(f"Leállás-értesítő Telegram küldése sikertelen: {tg_exc}")
        send_command_replies(
            state,
            status_requested=status_requested,
            forecast_requested=forecast_requested,
            new_update_id=new_update_id,
            now_ts=time.time(),
            telegram_failed=telegram_failed,
        )
        save_state(state)
        raise SystemExit(1) from api_exc

    now_ts = time.time()
    fetched_at_iso = datetime.now(TIMEZONE).isoformat(timespec="seconds")
    fresh_analysis: dict | None = None
    fresh_series: list[tuple[str, float]] | None = None
    current_step = "Analyze Next 2.5 Hours"
    try:
        fresh_analysis, fresh_series = analyze_rain(forecast)
        critical = fresh_analysis["critical"]
        state["lastForecastAt"] = fetched_at_iso
        state["lastForecast"] = dict(fresh_analysis)

        current_step = "Track Success State"
        should_notify_recovery = handle_api_success(state)

        if should_notify_recovery:
            current_step = "Send Recovery Telegram"
            send_telegram(
                "Helyreállt a Rain Alert szolgáltatás",
                "Az időjárás-előrejelzés lekérdezése 30 perce (3 egymást követő futás) "
                "stabilan működik, a Rain Alert szolgáltatás helyreállt.",
                state,
            )
            state["state"] = "OK"
            state["consecutiveSuccesses"] = 0
            print("Helyreállás-értesítő Telegram üzenet elküldve.")

        if critical:
            last_alert = state.get("lastAlertSentAt")
            if not is_valid_number(last_alert) or (now_ts - float(last_alert)) >= ONE_HOUR_SEC:
                current_step = "Send Rain Alert Telegram"
                alert_html = build_alert_report_html(fresh_analysis, fresh_series, fetched_at_iso)
                send_telegram_html_with_fallback(alert_html, state=state)
                state["lastAlertSentAt"] = now_ts
                print(f"Esőriasztás elküldve Telegramon: {fresh_analysis['rainCategory']}")
            else:
                print("Kritikus eső várható, de 1 órán belül már ment ki riasztás.")
        else:
            print(
                f"Nincs kritikus eső (max={fresh_analysis['maxPer15min']} mm, "
                f"total={fresh_analysis['totalWindow']} mm)."
            )

        reset_runtime_error_state(state)
    except TelegramSendError as tg_exc:
        telegram_failed = True
        print(f"Telegram hiba ({current_step}): {tg_exc}")
        send_command_replies(
            state,
            status_requested=status_requested,
            forecast_requested=forecast_requested,
            new_update_id=new_update_id,
            now_ts=now_ts,
            telegram_failed=telegram_failed,
            fresh_analysis=fresh_analysis,
            fresh_series=fresh_series,
            fresh_fetched_at=fetched_at_iso,
        )
        save_state(state)
        raise SystemExit(1) from tg_exc
    except Exception as exc:
        safe_err = mask_secret(str(exc))
        print(f"Futási hiba ({current_step}): {safe_err}")
        try:
            handle_runtime_error(state, current_step, safe_err, now_ts)
        except TelegramSendError as tg_exc:
            telegram_failed = True
            print(f"Error Handler Telegram küldése sikertelen: {tg_exc}")
        send_command_replies(
            state,
            status_requested=status_requested,
            forecast_requested=forecast_requested,
            new_update_id=new_update_id,
            now_ts=now_ts,
            telegram_failed=telegram_failed,
            fresh_analysis=fresh_analysis,
            fresh_series=fresh_series,
            fresh_fetched_at=fetched_at_iso,
        )
        save_state(state)
        raise SystemExit(1) from exc

    send_command_replies(
        state,
        status_requested=status_requested,
        forecast_requested=forecast_requested,
        new_update_id=new_update_id,
        now_ts=now_ts,
        telegram_failed=telegram_failed,
        fresh_analysis=fresh_analysis,
        fresh_series=fresh_series,
        fresh_fetched_at=fetched_at_iso,
    )
    save_state(state)


if __name__ == "__main__":
    main()
