"""Telegram notifications (conclusions and failures). Never raises: a notification
problem must not break a conversion."""
from __future__ import annotations

import html
import json
import ssl
import time
import uuid
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ATTEMPTS = 3
RETRY_DELAY = 5
TIMEOUT = 20
CAPTION_MAX = 1024
REASON_MAX = 900
API = "https://api.telegram.org"


@dataclass
class TelegramConfig:
    enabled: bool
    bot_token: str
    chat_id: str
    topic_id: str = ""
    failure_chat_id: str = ""
    instance: str = ""


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (URLError, TimeoutError, OSError))


def _ssl_context() -> ssl.SSLContext:
    """Raízes do sistema + certifi. O Windows baixa raízes sob demanda e o Python só lê as
    já instaladas (no servidor faltava a GoDaddy G2 do api.telegram.org)."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return ctx


def _open(req: Request, timeout: float):
    return urlopen(req, timeout=timeout, context=_ssl_context())


def _multipart(fields: dict, photo: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="capa.jpg"\r\n'
                 f"Content-Type: image/jpeg\r\n\r\n".encode() + photo + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _post(opener, req: Request, sleep) -> bool:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with opener(req, timeout=TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
                return bool(data.get("ok", True))
        except Exception as exc:  # noqa: BLE001
            if attempt >= ATTEMPTS or not _retryable(exc):
                print(f"[telegram] envio falhou: {type(exc).__name__}: {exc}", flush=True)
                return False
            sleep(RETRY_DELAY)
    return False


def send(cfg: TelegramConfig, text: str, *, failure: bool = False, photo: bytes | None = None,
         opener=None, sleep=time.sleep) -> bool:
    opener = opener or _open
    try:
        chat = (cfg.failure_chat_id or cfg.chat_id) if failure else cfg.chat_id
        if not cfg.enabled or not cfg.bot_token or not chat:
            return False
        if cfg.instance:
            text = f"<b>[{_esc(cfg.instance)}]</b> {text}"
        fields = {"chat_id": chat, "parse_mode": "HTML"}
        if cfg.topic_id and not failure:
            fields["message_thread_id"] = cfg.topic_id
        base = f"{API}/bot{cfg.bot_token}"
        if photo:
            body, ctype = _multipart(dict(fields, caption=text[:CAPTION_MAX]), photo)
            req = Request(f"{base}/sendPhoto", data=body, headers={"Content-Type": ctype}, method="POST")
            if _post(opener, req, sleep):
                return True
        body = urlencode(dict(fields, text=text, disable_web_page_preview="true")).encode("utf-8")
        req = Request(f"{base}/sendMessage", data=body,
                      headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        return _post(opener, req, sleep)
    except Exception:  # noqa: BLE001
        return False


def _gb(n: int) -> str:
    return f"{n / 1_000_000_000:.1f}".replace(".", ",") + " GB"


def _title(event: dict) -> str:
    if event.get("kind") == "movie":
        year = f" ({event['year']})" if event.get("year") else ""
        return f"{event.get('title') or event.get('series') or '?'}{year}"
    return str(event.get("series") or "?")


_STAGES = (("download", "download"), ("convert", "conversão"), ("validate", "validação"), ("upload", "envio"))


def _dur(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}min"
    return f"{m}min{s:02d}s" if s else f"{m}min"


def _timing_line(files: list[dict]) -> str | None:
    totals: dict[str, int] = {}
    for f in files:
        for key, value in (f.get("timings") or {}).items():
            try:
                totals[key] = totals.get(key, 0) + int(value)
            except (TypeError, ValueError):
                continue
    total = sum(totals.values())
    if not total:
        return None
    parts = [f"{label} {_dur(totals[key])}" for key, label in _STAGES if totals.get(key)]
    return f"Tempo: {_dur(total)}" + (f" ({', '.join(parts)})" if parts else "")


def format_job_done(files: list[dict]) -> str:
    before = sum(int(f.get("original_bytes") or 0) for f in files)
    after = sum(int(f.get("encoded_bytes") or 0) for f in files)
    pct = round((1 - after / before) * 100) if before else 0
    titles = []
    for f in files:
        if _title(f) not in titles:
            titles.append(_title(f))
    lines = [f"✅ <b>Conversão concluída</b>: {_esc(', '.join(titles))}"]
    episodes = [f"S{int(f.get('season') or 0):02d}E{int(f.get('episode') or 0):02d}"
                for f in files if f.get("kind") != "movie"]
    if episodes:
        lines.append(f"Episódios ({len(episodes)}): {', '.join(episodes)}")
    lines.append(f"{_gb(before)} → {_gb(after)} (−{pct}%)")
    modes = []
    for f in files:
        if f.get("mode") and f["mode"] not in modes:
            modes.append(f["mode"])
    if modes:
        lines.append(f"Modo: {_esc(', '.join(modes))}")
    timing = _timing_line(files)
    if timing:
        lines.append(timing)
    return "\n".join(lines)


def format_failure(label: str, stage: str, reason: str) -> str:
    reason = str(reason or "")
    if len(reason) > REASON_MAX:
        reason = reason[:REASON_MAX] + "…"
    return f"❌ <b>Falha</b> em {_esc(stage)}: {_esc(label)}\n{_esc(reason)}"


def format_warning(text: str) -> str:
    return f"⚠️ {_esc(text)}"
