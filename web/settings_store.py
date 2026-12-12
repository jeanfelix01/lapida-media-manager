"""Central storage for the .ini files edited by the Settings tab.

- Line-based edits keep comments, order and values containing '='.
- Writes are atomic (tmp + os.replace), serialized by one lock and preceded
  by a daily .bak copy.
- Secrets are masked on the way out and kept when a masked value comes back.

Design: docs/superpowers/specs/2026-12-01-settings-tab-design.md
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import threading
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

INI_LOCK = threading.RLock()

SECRET_KEYS = {"apikey", "api_key", "token", "password", "pass", "webhook_token", "plex_token", "sonarr_apikey", "bot_token"}
MASK_PREFIX = "****"


# ── Secrets ────────────────────────────────────────────────────────


def is_secret(key: str) -> bool:
    return str(key).strip().casefold() in SECRET_KEYS


def mask(value: str) -> str:
    value = str(value or "")
    return f"{MASK_PREFIX}{value[-4:]}" if value else ""


def keep_secret(incoming, current: str) -> str:
    """A masked value coming back from the UI means 'keep the stored one'."""
    incoming = "" if incoming is None else str(incoming).strip()
    if incoming.startswith(MASK_PREFIX):
        return current
    return incoming


# ── URLs ───────────────────────────────────────────────────────────


def split_url(url: str) -> dict:
    """'http://host:8989/sonarr' -> {host, port, ssl, webroot}. Empty url -> empty host."""
    url = str(url or "").strip()
    if not url:
        return {"host": "", "port": 0, "ssl": False, "webroot": ""}
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"URL deve começar com http:// ou https:// ({url})")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"porta inválida na URL ({url})") from exc
    if not parts.hostname:
        raise ValueError(f"URL sem host ({url})")
    ssl = parts.scheme == "https"
    return {
        "host": parts.hostname,
        "port": port or (443 if ssl else 80),
        "ssl": ssl,
        "webroot": parts.path.rstrip("/"),
    }


def join_url(host: str, port, ssl: bool, webroot: str = "") -> str:
    host = str(host or "").strip()
    if not host:
        return ""
    scheme = "https" if ssl else "http"
    webroot = str(webroot or "").strip().rstrip("/")
    if webroot and not webroot.startswith("/"):
        webroot = "/" + webroot
    port_part = f":{int(port)}" if port else ""
    return f"{scheme}://{host}{port_part}{webroot}"


# ── INI editing ────────────────────────────────────────────────────


def _read_plain(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # keep key case
    if Path(path).is_file():
        parser.read(path, encoding="utf-8")
    return parser


def read_ini(path: Path) -> configparser.ConfigParser:
    """Parse an .ini; for the registered config.ini the secrets from secrets.ini are overlaid."""
    parser = _read_plain(path)
    secrets_path = _secrets_for(path)
    if secrets_path is not None:
        secrets = _read_plain(secrets_path)
        for (section, key), (s_section, s_key) in SECRET_MAP.items():
            if secrets.has_option(s_section, s_key):
                if not parser.has_section(section):
                    parser.add_section(section)
                parser.set(section, key, secrets.get(s_section, s_key))
    return parser


# ── Secrets file (secrets.ini) ─────────────────────────────────────
#
# Every credential lives in one file at the project root (ignored by git).
# config.ini keeps only machine settings. Callers keep reading and writing
# config.ini keys (e.g. [Behavior] sonarr_apikey): read_ini overlays the
# secrets and write_ini_updates routes the secret keys to secrets.ini.

# (config.ini section, key) -> (secrets.ini section, key)
SECRET_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("Behavior", "sonarr_apikey"): ("Sonarr", "apikey"),
    ("Radarr", "apikey"): ("Radarr", "apikey"),
    ("Automation", "plex_token"): ("Plex", "token"),
    ("qBittorrent", "username"): ("qBittorrent", "username"),
    ("qBittorrent", "password"): ("qBittorrent", "password"),
    ("Telegram", "bot_token"): ("Telegram", "bot_token"),
    ("Automation", "webhook_token"): ("Automation", "webhook_token"),
}

# Integration credentials the old code copied into every autoProcess*.ini (profile section, key).
PROFILE_SECRET_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("Sonarr", "apikey"): ("Sonarr", "apikey"),
    ("Radarr", "apikey"): ("Radarr", "apikey"),
    ("Plex", "token"): ("Plex", "token"),
    ("qBittorrent", "username"): ("qBittorrent", "username"),
    ("qBittorrent", "password"): ("qBittorrent", "password"),
}
# Credential-like keys blanked in the profiles (SMA's own post-processors, unused here).
PROFILE_CREDENTIAL_KEYS = {"apikey", "api_key", "token", "password", "pass", "username", "user"}

SECRETS_HEADER = """\
# Lapida: credenciais (NUNCA versionar; o .gitignore já ignora este arquivo).
# Gerado/atualizado pela aba Configurações. Modelo: secrets.example.ini
"""

_registered: dict[str, Path | None] = {"config": None, "secrets": None}


def configure_secrets(config_path: Path | None, secrets_path: Path | None) -> None:
    """Register which config.ini gets its secrets from which secrets.ini (None disables)."""
    _registered["config"] = Path(config_path).resolve() if config_path else None
    _registered["secrets"] = Path(secrets_path).resolve() if secrets_path else None


def _secrets_for(path: Path) -> Path | None:
    config, secrets = _registered["config"], _registered["secrets"]
    if config is None or secrets is None:
        return None
    return secrets if Path(path).resolve() == config else None


def _restrict_permissions(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def migrate_secrets(config_path: Path, secrets_path: Path, profiles_dir: Path | None = None) -> list[str]:
    """Move credentials from config.ini and the autoProcess*.ini profiles into secrets.ini.

    A value already in secrets.ini wins. The old copies are blanked (the daily .bak keeps them).
    Returns a list of what was moved/cleared, for the log.
    """
    report: list[str] = []
    with INI_LOCK:
        secrets = _read_plain(secrets_path)
        to_secrets: list[tuple[str, str, str]] = []

        def take(s_section: str, s_key: str, value: str, origin: str) -> None:
            pending = {(s, k) for s, k, _ in to_secrets}
            if value and not secrets.get(s_section, s_key, fallback="").strip() and (s_section, s_key) not in pending:
                to_secrets.append((s_section, s_key, value))
                report.append(f"{origin} -> secrets.ini [{s_section}] {s_key}")

        config_blank: list[tuple[str, str, str]] = []
        if Path(config_path).is_file():
            cfg = _read_plain(config_path)
            for (section, key), (s_section, s_key) in SECRET_MAP.items():
                value = cfg.get(section, key, fallback="").strip()
                if value:
                    take(s_section, s_key, value, f"config.ini [{section}] {key}")
                    config_blank.append((section, key, ""))

        profile_blank: dict[Path, list[tuple[str, str, str]]] = {}
        if profiles_dir is not None:
            for name in list_profiles(profiles_dir):
                path = Path(profiles_dir) / name
                prof = _read_plain(path)
                rows = []
                for section in prof.sections():
                    if section not in HIDDEN_SECTIONS:
                        continue
                    for key, value in prof.items(section, raw=True):
                        is_credential = section == "Subtitle.Subliminal.Auth" or key.casefold() in PROFILE_CREDENTIAL_KEYS
                        if not is_credential or not value.strip():
                            continue
                        target = PROFILE_SECRET_MAP.get((section, key))
                        if target:
                            take(*target, value.strip(), f"{name} [{section}] {key}")
                        rows.append((section, key, ""))
                if rows:
                    profile_blank[path] = rows
                    report.append(f"{name}: {len(rows)} credencial(is) apagada(s) do perfil")

        # Secrets first: nothing is blanked unless it is safely stored.
        if to_secrets:
            _write_secrets(secrets_path, to_secrets)
        if config_blank:
            _write_plain(Path(config_path), config_blank)
        for path, rows in profile_blank.items():
            _write_plain(path, rows, create=False)
    return report


def update_ini_value(lines: list[str], section: str, key: str, value: str, create: bool = True) -> list[str]:
    """Set `key = value` inside [section], preserving comments and order.

    With create=False a missing section or key raises KeyError instead of
    being added.
    """
    section_re = re.compile(rf"^\s*\[{re.escape(section)}\]\s*$")
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*(=|$)")

    in_section = False
    section_found = False
    key_found = False
    new_lines: list[str] = []

    def append_missing_key() -> None:
        nonlocal key_found
        if not create:
            raise KeyError(f"[{section}] {key}")
        # Insert before trailing blank lines of the section.
        insert_at = len(new_lines)
        while insert_at > 0 and not new_lines[insert_at - 1].strip():
            insert_at -= 1
        new_lines.insert(insert_at, f"{key} = {value}\n")
        key_found = True

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section and not key_found:
                append_missing_key()
            in_section = section_re.match(line) is not None
            section_found = section_found or in_section
            new_lines.append(line)
            continue

        if in_section and not key_found and key_re.match(line):
            if "=" in line:
                eq_idx = line.index("=")
                rest = line[eq_idx + 1:]
                spaces_after = rest[: len(rest) - len(rest.lstrip(" \t"))]
                new_lines.append(f"{line[: eq_idx + 1]}{spaces_after}{value}\n")
            else:
                new_lines.append(f"{key} = {value}\n")
            key_found = True
            continue

        new_lines.append(line)

    if in_section and not key_found:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        append_missing_key()

    if not section_found:
        if not create:
            raise KeyError(f"[{section}]")
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(f"\n[{section}]\n")
        new_lines.append(f"{key} = {value}\n")

    return new_lines


def _daily_backup(path: Path) -> None:
    if not path.is_file():
        return
    bak = path.with_name(f"{path.name}.{date.today():%Y%m%d}.bak")
    if not bak.exists():
        shutil.copy2(path, bak)


def write_ini_updates(path: Path, updates: list[tuple[str, str, str]], create: bool = True) -> None:
    """Apply (section, key, value) updates atomically. All-or-nothing.

    For the registered config.ini, secret keys go to secrets.ini (and any old copy left in
    config.ini is blanked)."""
    path = Path(path)
    secrets_path = _secrets_for(path)
    if secrets_path is None:
        _write_plain(path, updates, create=create)
        return
    with INI_LOCK:
        plain, secret = [], []
        current = _read_plain(path)
        for section, key, value in updates:
            target = SECRET_MAP.get((section, key))
            if target is None:
                plain.append((section, key, value))
                continue
            secret.append((*target, value))
            if current.get(section, key, fallback=""):
                plain.append((section, key, ""))
        if secret:
            _write_secrets(secrets_path, secret)
        if plain:
            _write_plain(path, plain, create=create)


def _write_secrets(path: Path, updates: list[tuple[str, str, str]]) -> None:
    path = Path(path)
    with INI_LOCK:
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(SECRETS_HEADER, encoding="utf-8")
            _restrict_permissions(path)
        _write_plain(path, updates)
        _restrict_permissions(path)


def _write_plain(path: Path, updates: list[tuple[str, str, str]], create: bool = True) -> None:
    path = Path(path)
    with INI_LOCK:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        lines = text.splitlines(keepends=True)
        for section, key, value in updates:
            lines = update_ini_value(lines, section, key, str(value), create=create)
        new_text = "".join(lines)
        if new_text == text:
            return
        check = configparser.ConfigParser(interpolation=None)
        check.read_string(new_text)  # never write an unparseable file
        _daily_backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, path)


# ── Config groups (config.ini) ─────────────────────────────────────

PLATFORMS = ["auto", "macos", "nvidia", "rtx3070", "qsv", "qsv-fast", "qsv-quality", "amd", "bc250", "cpu"]
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Field:
    def __init__(self, key: str, section: str, kind: str, label: str, default=None, choices=None, hint: str = ""):
        self.key, self.section, self.kind, self.label = key, section, kind, label
        self.default, self.choices, self.hint = default, choices, hint

    def describe(self) -> dict:
        return {"key": self.key, "kind": self.kind, "label": self.label, "choices": self.choices, "hint": self.hint}


GROUPS: dict[str, list[Field]] = {
    "media_manager": [
        Field("work_dir", "Paths", "path", "Pasta de trabalho (manual)", ""),
        Field("platform_target", "Behavior", "choice", "Plataforma de conversão", "auto", PLATFORMS),
        Field("auto_work_dir", "Behavior", "path", "Pasta de trabalho (automático)", ""),
        Field("skip_tag", "Behavior", "text", "Tag dos arquivos convertidos", "",
              hint="Opcional. Ex.: -MinhaTag → Serie.S01E01...H.264-MinhaTag.mkv. Arquivo com a tag não é convertido de novo e "
                   "permite criar um Custom Format no Sonarr/Radarr. Vazio = nome sem tag."),
        Field("min_size_mb", "Behavior", "int", "Tamanho mínimo para converter vídeo (MB)", 0),
        Field("prefetch", "Behavior", "int", "Episódios baixados antecipadamente", 2,
              hint="Quantos episódios seguintes baixar enquanto converte (0 desliga)."),
        Field("validate_output", "Behavior", "bool", "Validar a saída antes de substituir o original", True,
              hint="Duração, faixas, decodificação e tamanho; se reprovar, o original fica intacto."),
    ],
    "automation": [
        Field("enabled", "Automation", "bool", "Automação ativa", False),
        Field("radarr_enabled", "Automation", "bool", "Converter filmes do Radarr", False,
              hint="Lê o histórico do Radarr e aceita o webhook /api/auto/radarr."),
        Field("paused", "Automation", "bool", "Pausada", False),
        Field("window_start", "Automation", "time", "Converter a partir de", "00:00"),
        Field("window_end", "Automation", "time", "Converter até", "23:59"),
        Field("scan_minutes", "Automation", "int", "Consultar o Sonarr a cada (min)", 2,
              hint="Intervalo da busca por novos imports no histórico do Sonarr."),
        Field("settle_minutes", "Automation", "int", "Espera mínima após import (min)", 0,
              hint="0 = tenta na hora; se o arquivo ainda não estiver no mount, revalida."),
        Field("recheck_minutes", "Automation", "int", "Revalidar o mount a cada (min)", 2,
              hint="Se o arquivo ainda não apareceu no Y:, tenta de novo após esse tempo (desiste em 24h)."),
        Field("skip_groups", "Automation", "text", "Grupos ignorados (já otimizados)", "",
              hint="Grupos de release que já vêm otimizados (separados por vírgula). A sua tag é sempre ignorada."),
        Field("platform_target", "Automation", "choice", "Plataforma da automação", "", [""] + PLATFORMS,
              hint="Vazio = usa a plataforma geral do Lapida."),
        Field("rclone_remote", "Automation", "text", "Remote do rclone (Drive)", "",
              hint="Ex.: netfelix: — usado quando o Y: (RaiDrive) ainda não mostra o arquivo. Vazio desliga."),
        Field("unmonitor_after", "Automation", "bool", "Desmonitorar no Sonarr/Radarr após converter", True,
              hint="Depois da troca, desmonitora o episódio DUAL (e a temporada, se toda convertida) ou o filme."),
        Field("rclone_local_root", "Automation", "path", "Pasta do Y: equivalente ao remote", "",
              hint="Ex.: Y:\\NetFelix (netfelix:Netfelix-Midias = Y:\\NetFelix\\Netfelix-Midias)."),
    ],
    "telegram": [
        Field("enabled", "Telegram", "bool", "Notificar no Telegram", False),
        Field("bot_token", "Telegram", "text", "Token do bot", "", hint="Criado no @BotFather."),
        Field("chat_id", "Telegram", "text", "Chat das conclusões", ""),
        Field("topic_id", "Telegram", "text", "Tópico (só grupos com tópicos)", ""),
        Field("failure_chat_id", "Telegram", "text", "Chat das falhas", "", hint="Vazio = usa o chat das conclusões."),
    ],
    "instance": [
        Field("name", "Instance", "text", "Nome desta máquina", "",
              hint="Aparece no topo do painel, no título da aba e no Telegram. Vazio = nome do computador."),
    ],
    "paths": [
        Field("sonarr_path_root", "Behavior", "text", "Raiz no servidor (Sonarr/Radarr/Plex)", "",
              hint="Ex.: /home/usuario/MergerFS/Netfelix-Midias"),
        Field("local_path_root", "Behavior", "path", "Mesma pasta no Windows", "",
              hint="Ex.: Y:\\NetFelix\\Netfelix-Midias"),
    ],
}


def _typed(kind: str, raw, default):
    if raw is None:
        return default
    if kind == "bool":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if kind == "int":
        try:
            return int(str(raw).strip() or 0)
        except ValueError:
            return default
    return raw


def read_group(cfg_path: Path, group: str) -> dict:
    fields = GROUPS[group]
    parser = read_ini(cfg_path)
    values = {}
    for f in fields:
        raw = parser.get(f.section, f.key, fallback=None)
        value = _typed(f.kind, raw, f.default)
        values[f.key] = mask(value) if is_secret(f.key) else value
    return {"fields": [f.describe() for f in fields], "values": values}


def _validate(f: Field, value) -> str:
    if f.kind == "bool":
        if isinstance(value, bool):
            return "true" if value else "false"
        if str(value).strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
            return "true" if str(value).strip().lower() in ("1", "true", "yes", "on") else "false"
        raise ValueError(f"{f.key}: use verdadeiro/falso")
    if f.kind == "int":
        try:
            number = int(str(value).strip())
        except ValueError:
            raise ValueError(f"{f.key}: deve ser um número inteiro") from None
        if number < 0:
            raise ValueError(f"{f.key}: não pode ser negativo")
        return str(number)
    if f.kind == "time":
        text = str(value).strip()
        if not _TIME_RE.match(text):
            raise ValueError(f"{f.key}: use o formato HH:MM (00:00 a 23:59)")
        return text
    if f.kind == "choice":
        text = str(value).strip()
        if f.choices and text not in f.choices:
            raise ValueError(f"{f.key}: opção inválida ({text})")
        return text
    return str(value if value is not None else "").strip()


def write_group(cfg_path: Path, group: str, data: dict) -> None:
    if group not in GROUPS:
        raise ValueError(f"grupo desconhecido: {group}")
    by_key = {f.key: f for f in GROUPS[group]}
    unknown = [k for k in data if k not in by_key]
    if unknown:
        raise ValueError(f"campo desconhecido: {', '.join(unknown)}")
    parser = read_ini(cfg_path)
    updates = []
    for key, value in data.items():
        f = by_key[key]
        if is_secret(key):
            value = keep_secret(value, parser.get(f.section, key, fallback=""))
        updates.append((f.section, key, _validate(f, value)))
    if updates:
        write_ini_updates(cfg_path, updates)


# ── Integrations ───────────────────────────────────────────────────

INTEGRATIONS = ("sonarr", "radarr", "plex", "qbittorrent")
PROFILE_SECTION = {"sonarr": "Sonarr", "radarr": "Radarr", "plex": "Plex", "qbittorrent": "qBittorrent"}


def _integration_raw(parser: configparser.ConfigParser, name: str) -> dict:
    """Unmasked integration state from config.ini: {url, secret fields...}."""
    if name == "sonarr":
        host = parser.get("Behavior", "sonarr_host", fallback="").strip()
        port = parser.get("Behavior", "sonarr_port", fallback="8989").strip() or "8989"
        ssl = parser.get("Behavior", "sonarr_ssl", fallback="false").strip().lower() == "true"
        webroot = parser.get("Behavior", "sonarr_webroot", fallback="").strip()
        return {"url": join_url(host, port, ssl, webroot),
                "apikey": parser.get("Behavior", "sonarr_apikey", fallback="").strip()}
    if name == "plex":
        return {"url": parser.get("Automation", "plex_url", fallback="").strip(),
                "token": parser.get("Automation", "plex_token", fallback="").strip()}
    if name == "radarr":
        return {"url": parser.get("Radarr", "url", fallback="").strip(),
                "apikey": parser.get("Radarr", "apikey", fallback="").strip()}
    if name == "qbittorrent":
        return {"url": parser.get("qBittorrent", "url", fallback="").strip(),
                "username": parser.get("qBittorrent", "username", fallback="").strip(),
                "password": parser.get("qBittorrent", "password", fallback="").strip()}
    raise ValueError(f"integração desconhecida: {name}")


def integration_values(cfg_path: Path, name: str) -> dict:
    """Unmasked values (server-side use only: tests of connection, propagation)."""
    return _integration_raw(read_ini(cfg_path), name)


def read_integrations(cfg_path: Path) -> dict:
    parser = read_ini(cfg_path)
    out = {}
    for name in INTEGRATIONS:
        raw = _integration_raw(parser, name)
        out[name] = {k: (mask(v) if is_secret(k) else v) for k, v in raw.items()}
    return out


def _config_rows(name: str, values: dict) -> list[tuple[str, str, str]]:
    parts = split_url(values["url"])
    if name == "sonarr":
        rows = [("Behavior", "sonarr_host", parts["host"]), ("Behavior", "sonarr_apikey", values["apikey"])]
        if parts["host"]:
            rows += [("Behavior", "sonarr_port", str(parts["port"])),
                     ("Behavior", "sonarr_ssl", "true" if parts["ssl"] else "false"),
                     ("Behavior", "sonarr_webroot", parts["webroot"])]
        return rows
    if name == "plex":
        return [("Automation", "plex_url", values["url"].rstrip("/")), ("Automation", "plex_token", values["token"])]
    section = PROFILE_SECTION[name]
    return [(section, k, (v.rstrip("/") if k == "url" else v)) for k, v in values.items()]


def write_integration(cfg_path: Path, name: str, data: dict) -> None:
    """Save an integration: URL in config.ini, credentials in secrets.ini.

    The converter profiles are not touched: SMA's manual.py (all the runner uses) only reads
    them for Plex when [Plex] refresh = True, which no profile does. Keeping credentials out of
    the profiles lets them live in git.
    """
    if name not in INTEGRATIONS:
        raise ValueError(f"integração desconhecida: {name}")
    with INI_LOCK:
        current = _integration_raw(read_ini(cfg_path), name)
        unknown = [k for k in data if k not in current]
        if unknown:
            raise ValueError(f"campo desconhecido: {', '.join(unknown)}")
        merged = dict(current)
        for key, value in data.items():
            merged[key] = keep_secret(value, current[key]) if is_secret(key) else str(value or "").strip()
        split_url(merged["url"])  # validate before touching any file
        write_ini_updates(cfg_path, _config_rows(name, merged))


# ── Converter profiles (autoProcess*.ini) ──────────────────────────

HIDDEN_SECTIONS = {
    "Sonarr", "Radarr", "Plex", "qBittorrent", "Sickbeard", "Sickrage", "SABNZBD",
    "Deluge", "uTorrent", "Whisparr", "Subtitle.Subliminal.Auth",
}
_PROFILE_RE = re.compile(r"^autoProcess[\w.\-]*\.ini$")
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")


def list_profiles(profiles_dir: Path) -> list[str]:
    d = Path(profiles_dir)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_file() and _PROFILE_RE.match(p.name))


def _profile_path(profiles_dir: Path, name: str) -> Path:
    if not _PROFILE_RE.match(str(name)) or name not in list_profiles(profiles_dir):
        raise ValueError(f"perfil inválido: {name}")
    return Path(profiles_dir) / name


def _value_kind(value: str) -> str:
    if value in ("True", "False"):
        return "bool"
    if _NUMBER_RE.match(value):
        return "number"
    return "text"


def read_profile(profiles_dir: Path, name: str) -> list[dict]:
    parser = read_ini(_profile_path(profiles_dir, name))
    sections = []
    for section in parser.sections():
        if section in HIDDEN_SECTIONS:
            continue
        fields = []
        for key, value in parser.items(section, raw=True):
            if is_secret(key):
                fields.append({"key": key, "value": mask(value), "kind": "secret"})
            else:
                fields.append({"key": key, "value": value, "kind": _value_kind(value)})
        sections.append({"section": section, "fields": fields})
    return sections


def write_profile_value(profiles_dir: Path, name: str, section: str, key: str, value) -> None:
    path = _profile_path(profiles_dir, name)
    if section in HIDDEN_SECTIONS:
        raise ValueError(f"[{section}] é gerenciada em Integrações")
    parser = read_ini(path)
    if not parser.has_option(section, key):
        raise ValueError(f"[{section}] {key} não existe neste perfil")
    current = parser.get(section, key, raw=True)
    kind = "secret" if is_secret(key) else _value_kind(current)
    if kind == "secret":
        text = keep_secret(value, current)
    elif kind == "bool":
        if isinstance(value, bool):
            text = "True" if value else "False"
        elif str(value).strip().lower() in ("true", "false"):
            text = "True" if str(value).strip().lower() == "true" else "False"
        else:
            raise ValueError(f"{key}: use verdadeiro/falso")
    elif kind == "number":
        text = str(value).strip()
        if not _NUMBER_RE.match(text):
            raise ValueError(f"{key}: deve ser um número")
    else:
        text = str(value if value is not None else "").strip()
    write_ini_updates(path, [(section, key, text)], create=False)
