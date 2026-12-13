"""Checkup dos perfis autoProcess.*.ini contra o padrão (sma-h264/padrao.ini). Issue #8.

As atualizações não sobrescrevem os perfis de uma instalação (guardam ajustes da máquina),
então um perfil antigo pode ficar fora do padrão sem ninguém ver: um perfil com
embed-image-subs = False, por exemplo, descarta a legenda em português do tipo imagem e a
conversão inteira acaba reprovada na validação. Este módulo compara cada perfil com o padrão
e, com --fix, corrige só as chaves divergentes (com backup).

Uso: python sickbeard/profile_check.py [--config-dir DIR] [--fix]
"""
from __future__ import annotations

import argparse
import configparser
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

BASE_DIR = Path(__file__).resolve().parent
STANDARD_INI = BASE_DIR / "sma-h264" / "padrao.ini"
CONFIG_DIR = BASE_DIR / "sma-h264" / "config"

# Chaves em que basta o perfil conter os itens do padrão (o anime acrescenta idiomas).
CONTAINS = {("Audio", "languages"), ("Subtitle", "languages")}


class Divergence(NamedTuple):
    # NamedTuple, não @dataclass: a dataclass procura o módulo em sys.modules e o painel
    # (versões até o #9) carrega este arquivo só pelo caminho (#9).
    section: str
    key: str
    expected: str
    found: str | None  # None = chave ausente

    def describe(self) -> str:
        found = "ausente" if self.found is None else f"'{self.found}'"
        rule = "deve conter" if (self.section, self.key) in CONTAINS else "esperado"
        return f"[{self.section}] {self.key}: {found} ({rule} '{self.expected}')"


def _parser() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    return parser


def _items(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _same(expected: str, found: str) -> bool:
    norm = lambda v: ", ".join(_items(v)).lower()
    return norm(expected) == norm(found)


def load_standard(path: Path = STANDARD_INI) -> dict[str, dict[str, str]]:
    parser = _parser()
    parser.read(path, encoding="utf-8")
    return {s: {k: v.strip() for k, v in parser[s].items()} for s in parser.sections()}


def check_profile(ini: Path, standard: dict[str, dict[str, str]] | None = None) -> list[Divergence]:
    standard = load_standard() if standard is None else standard
    parser = _parser()
    parser.read(ini, encoding="utf-8")
    out: list[Divergence] = []
    for section, keys in standard.items():
        for key, expected in keys.items():
            found = parser.get(section, key, fallback=None)
            if found is not None:
                found = found.strip()
            if (section, key) in CONTAINS:
                ok = found is not None and {i.lower() for i in _items(expected)} <= {i.lower() for i in _items(found)}
            else:
                ok = found is not None and _same(expected, found)
            if not ok:
                out.append(Divergence(section, key, expected, found))
    return out


def profiles(config_dir: Path = CONFIG_DIR) -> list[Path]:
    return sorted(p for p in config_dir.glob("autoProcess*.ini") if p.is_file())


def check_dir(config_dir: Path = CONFIG_DIR, standard: dict[str, dict[str, str]] | None = None) -> dict[str, list[Divergence]]:
    """Perfis fora do padrão: {nome do arquivo: divergências}. Vazio = tudo padronizado."""
    standard = load_standard() if standard is None else standard
    result = {}
    for ini in profiles(config_dir):
        divs = check_profile(ini, standard)
        if divs:
            result[ini.name] = divs
    return result


def _fixed_value(div: Divergence) -> str:
    if (div.section, div.key) in CONTAINS and div.found:
        have = _items(div.found)
        lower = {i.lower() for i in have}
        return ", ".join(have + [i for i in _items(div.expected) if i.lower() not in lower])
    return div.expected


def fix_profile(ini: Path, divergences: list[Divergence], backup_dir: Path | None = None) -> Path:
    """Corrige só as chaves divergentes, mantendo o resto do arquivo (comentários, ordem, fim
    de linha). Devolve o caminho do backup."""
    backup_dir = backup_dir or ini.parent / "_backup_padrao"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{ini.name}.{datetime.now():%Y%m%d-%H%M%S}"
    shutil.copy2(ini, backup)

    raw = ini.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    pending = {(d.section, d.key): _fixed_value(d) for d in divergences}

    out: list[str] = []
    section = None

    def flush_missing(sec: str | None) -> None:
        for (s, k), v in list(pending.items()):
            if s == sec:
                out.append(f"{k} = {v}")
                del pending[(s, k)]

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            # Chaves ausentes entram no fim da seção, antes das linhas em branco que a fecham.
            trailing = []
            while out and not out[-1].strip():
                trailing.append(out.pop())
            flush_missing(section)
            out.extend(trailing)
            section = stripped[1:-1]
            out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith((";", "#")) else None
        if key is not None and (section, key) in pending:
            out.append(f"{key} = {pending.pop((section, key))}")
            continue
        out.append(line)
    flush_missing(section)
    for section_name in dict.fromkeys(s for s, _ in pending):  # seções que nem existiam
        out.extend(["", f"[{section_name}]"])
        flush_missing(section_name)

    ini.write_bytes((newline.join(out) + newline).encode("utf-8"))
    return backup


def report(result: dict[str, list[Divergence]]) -> str:
    if not result:
        return "Perfis padronizados."
    lines = []
    for name, divs in result.items():
        lines.append(f"{name}: {len(divs)} chave(s) fora do padrão")
        lines.extend(f"  - {d.describe()}" for d in divs)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Confere os perfis autoProcess.*.ini contra o padrão (sma-h264/padrao.ini).")
    ap.add_argument("--config-dir", default=str(CONFIG_DIR), help="Pasta dos perfis (padrão: sma-h264/config)")
    ap.add_argument("--fix", action="store_true", help="Corrige as chaves fora do padrão (com backup em _backup_padrao)")
    args = ap.parse_args(argv)
    config_dir = Path(args.config_dir).expanduser().resolve()
    result = check_dir(config_dir)
    print(report(result))
    if result and args.fix:
        for name, divs in result.items():
            backup = fix_profile(config_dir / name, divs)
            print(f"Corrigido: {name} (backup: {backup})")
        result = check_dir(config_dir)
        print(report(result))
    return 1 if result else 0


if __name__ == "__main__":
    sys.exit(main())
