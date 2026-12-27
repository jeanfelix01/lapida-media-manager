#!/usr/bin/env python3
"""Install and update SMA (sickbeard_mp4_automator) without losing the Lapida changes.

SMA is not part of this repository. It is cloned from upstream at the commit pinned in
sma.lock, then:
  1. sma-patches/*.patch are applied (our changes to SMA's own code);
  2. sma-overlay/ is copied over it (config/custom.py, the hook SMA loads);
  3. a virtualenv is created in sickbeard_mp4_automator/.venv with SMA's requirements
     plus web/requirements.txt (the runner and the web app use it).

An update moves to a newer upstream commit, re-applies 1-3 and runs a smoke test; if any
step fails it goes back to the previous commit, so a broken update never stays installed.

Usage:
  python sickbeard/sma_manager.py install            # first install (or repair) at the pinned commit
  python sickbeard/sma_manager.py status             # installed vs upstream (fetches)
  python sickbeard/sma_manager.py update [--pin]     # latest upstream; --pin also writes sma.lock
  python sickbeard/sma_manager.py update --commit SHA
  python sickbeard/sma_manager.py save-patches       # after editing SMA by hand: rewrite sma-patches/

Only the standard library is used: this runs before the virtualenv exists.
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
PROJECT_DIR = HERE.parent
SMA_DIR = HERE / "sickbeard_mp4_automator"
PATCH_DIR = HERE / "sma-patches"
OVERLAY_DIR = HERE / "sma-overlay"
LOCK_FILE = HERE / "sma.lock"
PROFILES_DIR = HERE / "sma-h264" / "config"
WEB_REQUIREMENTS = PROJECT_DIR / "web" / "requirements.txt"

Log = Callable[[str], None]


class SmaError(RuntimeError):
    pass


# ── helpers ────────────────────────────────────────────────────────


def _run_git(args: tuple[str, ...], cwd: Path | None, timeout: int) -> bytes:
    exe = shutil.which("git")
    if not exe:
        raise SmaError("git não encontrado no PATH (instale o Git: https://git-scm.com/downloads)")
    # cwd is resolved at call time: SMA_DIR may be replaced (tests)
    proc = subprocess.run([exe, *args], cwd=str(cwd or SMA_DIR), capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip().splitlines()
        raise SmaError(f"git {' '.join(args)} falhou: {detail[-1] if detail else proc.returncode}")
    return proc.stdout


def git(*args: str, cwd: Path | None = None, timeout: int = 300) -> str:
    return _run_git(args, cwd, timeout).decode("utf-8", "replace").strip()


def git_bytes(*args: str, cwd: Path | None = None, timeout: int = 300) -> bytes:
    """Raw output: a diff kept for a rollback must not go through newline translation."""
    return _run_git(args, cwd, timeout)


def read_lock() -> dict:
    parser = configparser.ConfigParser()
    parser.read(LOCK_FILE, encoding="utf-8")
    sec = parser["sma"] if parser.has_section("sma") else {}
    return {
        "repo": sec.get("repo", "https://github.com/mdhiggins/sickbeard_mp4_automator.git"),
        "branch": sec.get("branch", "master"),
        "commit": sec.get("commit", ""),
    }


def write_lock(commit: str) -> None:
    lock = read_lock()
    LOCK_FILE.write_text(
        "# Versão do SMA testada com este repositório (sickbeard/sma_manager.py install usa este commit).\n"
        "# Atualize com: python sickbeard/sma_manager.py update --pin\n"
        f"[sma]\nrepo = {lock['repo']}\nbranch = {lock['branch']}\ncommit = {commit}\n",
        encoding="utf-8",
    )


def patches() -> list[Path]:
    return sorted(PATCH_DIR.glob("*.patch")) if PATCH_DIR.is_dir() else []


def venv_python() -> Path:
    if os.name == "nt":
        return SMA_DIR / ".venv" / "Scripts" / "python.exe"
    return SMA_DIR / ".venv" / "bin" / "python3"


def head() -> str:
    return git("rev-parse", "HEAD")


def _commit_info(rev: str) -> dict:
    sha, date, subject = git("log", "-1", "--format=%H%x1f%cI%x1f%s", rev).split("\x1f", 2)
    return {"sha": sha, "short": sha[:7], "date": date, "subject": subject}


# ── steps ──────────────────────────────────────────────────────────


def clean_tree() -> None:
    """Back to the pristine upstream files of HEAD (ignored files such as .venv and
    config/custom.py are kept).

    core.filemode = false: a clone made on macOS/Linux and used on Windows shows every
    script as changed (executable bit only); reset --hard cannot undo that and the next
    checkout aborts on any of them that upstream changed."""
    git("config", "core.filemode", "false")
    git("reset", "--hard", "-q", "HEAD")


def checkout(rev: str) -> None:
    git("-c", "advice.detachedHead=false", "checkout", "-q", "--force", "--detach", rev)


def apply_patches(log: Log = print) -> None:
    items = patches()
    for patch in items:  # check all first: never leave half the patches applied
        try:
            git("apply", "--check", str(patch))
        except SmaError as exc:
            raise SmaError(f"o patch {patch.name} não encaixa nesta versão do SMA: {exc}") from None
    for patch in items:
        git("apply", "--whitespace=nowarn", str(patch))
        log(f"patch aplicado: {patch.name}")


def copy_overlay(log: Log = print) -> None:
    if not OVERLAY_DIR.is_dir():
        return
    for src in OVERLAY_DIR.rglob("*"):
        if src.is_file() and "__pycache__" not in src.parts:
            dest = SMA_DIR / src.relative_to(OVERLAY_DIR)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            log(f"copiado: {dest.relative_to(SMA_DIR)}")


def ensure_venv(base_python: str = sys.executable, log: Log = print) -> None:
    py = venv_python()
    if not py.is_file():
        log("criando o ambiente virtual (.venv)...")
        subprocess.run([base_python, "-m", "venv", str(SMA_DIR / ".venv")], check=True)
        subprocess.run([str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"], check=True)
    reqs = [SMA_DIR / "setup" / "requirements.txt", WEB_REQUIREMENTS]
    args = [str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check"]
    for req in reqs:
        if req.is_file():
            args += ["-r", str(req)]
    log("instalando dependências (pip)...")
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise SmaError("pip install falhou: " + (proc.stderr or proc.stdout).strip()[-500:])


def parse_plan(out: str) -> dict:
    """The JSON plan that manual.py -oo prints after its log lines. On Windows SMA prints
    paths with bare backslashes (C:\\Users\\...), which is not valid JSON: escape them."""
    start = out.find("\n{")
    text = out[start + 1:] if start >= 0 else out
    try:
        return json.loads(text)
    except ValueError:
        # a backslash that does not already start \\ or \" becomes \\ (\\ and \" stay as they are)
        return json.loads(re.sub(r'\\(\\|")|\\', lambda m: m.group(0) if m.group(1) else "\\\\", text))


def smoke_test(log: Log = print) -> None:
    """SMA imports with our patches and plans a conversion of a tiny generated sample."""
    py = venv_python()
    if not py.is_file():
        raise SmaError(f"ambiente virtual ausente: {py}")
    check = ("from resources.readsettings import ReadSettings; "
             "from resources.mediaprocessor import MediaProcessor; "
             "from converter.avcodecs import NVEncH264Codec; "
             "import config.custom")
    proc = subprocess.run([str(py), "-c", check], cwd=str(SMA_DIR), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)
    if proc.returncode != 0:
        raise SmaError("o SMA não importa: " + (proc.stderr or proc.stdout).strip()[-500:])
    log("teste: SMA importa ok")

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    profile = PROFILES_DIR / "autoProcess.qsv.fast.ini"
    if not (ffmpeg and ffprobe and profile.is_file()):
        log("teste: ffmpeg/ffprobe fora do PATH; pulando o teste de planejamento")
        return
    with tempfile.TemporaryDirectory(prefix="mm-sma-smoke-") as tmp:
        sample = Path(tmp) / "Smoke.S01E01.mkv"
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=24",
                        "-f", "lavfi", "-i", "sine=duration=2",
                        "-c:v", "mpeg4", "-c:a", "mp3", "-b:a", "64k", "-shortest", str(sample)], check=True, timeout=60)
        # "pt-br" (sma-patches/04) and not just "pt": the usual name of a Brazilian subtitle
        (Path(tmp) / "Smoke.S01E01.pt-br.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nOla\n", encoding="utf-8")
        sys.path.insert(0, str(HERE))
        import modes  # noqa: E402 - sickbeard/modes.py, next to this file
        # full profile, and the composed one of a mode that copies subtitles (no default-language there)
        copy_subs = modes.compose_profile(profile, "video+audio", Path(tmp) / "autoProcess.video+audio.ini")
        for prof in (profile, copy_subs):
            proc = subprocess.run([str(py), "manual.py", "-a", "-oo", "-c", str(prof), "-i", str(sample)],
                                  cwd=str(SMA_DIR), capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=180)
            out = proc.stdout
            try:
                plan = parse_plan(out)
            except ValueError:
                raise SmaError("o SMA não gerou o plano de conversão: " + (proc.stderr or out).strip()[-500:]) from None
            commands = " ".join(plan.get("ffmpeg_commands") or [])
            if not commands:
                raise SmaError("o SMA não gerou nenhum comando ffmpeg no teste")
            if "-c:s:0 copy" not in commands:  # sma-patches/03: an external .srt is copied, not re-encoded
                raise SmaError("o patch de legenda externa não está ativo (esperava -c:s:0 copy)")
            if prof == profile and "-b:a:0 64k" not in commands:  # sma-patches/03: never above the source bitrate
                raise SmaError("o limite da taxa de áudio pela origem não está ativo (esperava -b:a:0 64k)")
            if "-metadata:s:s:0 language=por" not in commands:  # sma-patches/04
                raise SmaError(f"a legenda .pt-br.srt não saiu como português ({prof.name})")
    log("teste: plano de conversão ok")


def _prepare(log: Log) -> None:
    clean_tree()
    apply_patches(log)
    copy_overlay(log)


# ── commands ───────────────────────────────────────────────────────


def install(base_python: str = sys.executable, commit: str | None = None, log: Log = print) -> dict:
    lock = read_lock()
    target = commit or lock["commit"] or lock["branch"]
    if SMA_DIR.exists() and not (SMA_DIR / ".git").exists():
        old = SMA_DIR.with_name(f"{SMA_DIR.name}.antigo-{time.strftime('%Y%m%d-%H%M%S')}")
        log(f"{SMA_DIR.name} existe sem git; movido para {old.name}")
        SMA_DIR.rename(old)
    if not SMA_DIR.exists():
        log(f"clonando {lock['repo']}...")
        git("clone", "-q", lock["repo"], str(SMA_DIR), cwd=HERE, timeout=900)
    else:
        git("fetch", "-q", lock["repo"], lock["branch"], timeout=300)
    clean_tree()
    checkout(target)
    log(f"SMA no commit {head()[:7]}")
    _prepare(log)
    ensure_venv(base_python, log)
    smoke_test(log)
    return {"ok": True, "commit": head()}


def status(fetch: bool = True, limit: int = 30) -> dict:
    """Installed commit vs upstream. Never raises: errors go to the 'error' field."""
    out: dict = {"installed": None, "pinned": read_lock()["commit"], "upstream": None,
                 "behind": 0, "commits": [], "checked_at": time.time(), "error": None}
    try:
        if not (SMA_DIR / ".git").exists():
            raise SmaError("SMA não instalado (rode: python sickbeard/sma_manager.py install)")
        out["installed"] = _commit_info("HEAD")
        lock = read_lock()
        if fetch:
            git("fetch", "-q", lock["repo"], lock["branch"], timeout=120)
            upstream = git("rev-parse", "FETCH_HEAD")
        else:
            upstream = git("rev-parse", "FETCH_HEAD") if (SMA_DIR / ".git" / "FETCH_HEAD").exists() else out["installed"]["sha"]
        out["upstream"] = _commit_info(upstream)
        rows = git("log", f"--max-count={limit}", "--format=%H%x1f%cI%x1f%s", f"HEAD..{upstream}")
        out["commits"] = [dict(zip(("sha", "date", "subject"), r.split("\x1f", 2))) for r in rows.splitlines() if r]
        out["behind"] = int(git("rev-list", "--count", f"HEAD..{upstream}") or 0)
    except (SmaError, OSError, subprocess.SubprocessError) as exc:
        out["error"] = str(exc)
    return out


def update(commit: str | None = None, pin: bool = False, log: Log = print) -> dict:
    """Move to `commit` (default: latest upstream). Rolls back on any failure."""
    lock = read_lock()
    old = head()
    working = git_bytes("diff", "--binary")  # the tree that works today (upstream + our patches)
    git("fetch", "-q", lock["repo"], lock["branch"], timeout=300)
    target = git("rev-parse", commit or "FETCH_HEAD")
    if target == old:
        log("o SMA já está na versão mais nova")
        return {"ok": True, "commit": old, "changed": False}
    log(f"atualizando o SMA: {old[:7]} -> {target[:7]}")
    try:
        clean_tree()
        checkout(target)
        _prepare(log)
        ensure_venv(log=log)
        smoke_test(log)
    except Exception as exc:  # noqa: BLE001 - any failure means: go back
        log(f"falhou: {exc}")
        log(f"voltando para {old[:7]}...")
        try:
            clean_tree()
            checkout(old)
            if working.strip():
                with tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False) as fh:
                    fh.write(working)
                try:
                    git("apply", "--whitespace=nowarn", fh.name)
                finally:
                    os.unlink(fh.name)
            copy_overlay(log)
            log("versão anterior restaurada")
        except Exception as back_exc:  # noqa: BLE001
            log(f"ATENÇÃO: não consegui restaurar ({back_exc}); rode: python sickbeard/sma_manager.py install")
            return {"ok": False, "error": str(exc), "rolled_back": False, "commit": None}
        return {"ok": False, "error": str(exc), "rolled_back": True, "commit": old}
    if pin:
        write_lock(target)
        log("sma.lock atualizado (faça commit dele)")
    log("SMA atualizado")
    return {"ok": True, "commit": target, "changed": True, "previous": old}


def save_patches(log: Log = print) -> None:
    """Rewrite sma-patches/ from the current changes in SMA's tracked files (one patch per file)."""
    files = [f for f in git("diff", "--name-only").splitlines() if f]
    existing = {p.name: p for p in patches()}
    by_file: dict[str, Path] = {}
    for p in existing.values():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("+++ b/"):
                by_file[line[6:]] = p
    PATCH_DIR.mkdir(exist_ok=True)
    keep = set()
    next_number = max((int(n[:2]) for n in existing if n[:2].isdigit()), default=0) + 1
    for name in files:
        target = by_file.get(name)
        if target is None:  # a file we never patched before: next free number
            target = PATCH_DIR / f"{next_number:02d}-{name.replace('/', '-').removesuffix('.py')}.patch"
            next_number += 1
        target.write_bytes(git_bytes("diff", "--", name))
        keep.add(target.name)
        log(f"salvo: {target.name}")
    for name, p in existing.items():
        if name not in keep:
            p.unlink()
            log(f"removido (sem mudança no SMA): {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_install = sub.add_parser("install", help="instala/repara o SMA no commit do sma.lock")
    p_install.add_argument("--python", default=sys.executable, help="Python usado para criar a .venv")
    p_install.add_argument("--commit", help="outro commit em vez do sma.lock")
    p_status = sub.add_parser("status", help="versão instalada x oficial")
    p_status.add_argument("--json", action="store_true")
    p_update = sub.add_parser("update", help="atualiza para o commit mais novo (ou --commit)")
    p_update.add_argument("--commit")
    p_update.add_argument("--pin", action="store_true", help="grava o novo commit no sma.lock")
    sub.add_parser("save-patches", help="regrava sma-patches/ a partir das mudanças no SMA")
    sub.add_parser("test", help="só o teste rápido")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "install":
            install(args.python, args.commit)
        elif args.cmd == "status":
            st = status()
            if args.json:
                print(json.dumps(st, ensure_ascii=False, indent=2))
            elif st["error"]:
                print(f"erro: {st['error']}")
                return 1
            else:
                print(f"instalado: {st['installed']['short']} ({st['installed']['date'][:10]})  {st['installed']['subject']}")
                print(f"oficial:   {st['upstream']['short']} ({st['upstream']['date'][:10]})  {st['behind']} commit(s) à frente")
                for c in st["commits"]:
                    print(f"  {c['sha'][:7]} {c['date'][:10]} {c['subject']}")
        elif args.cmd == "update":
            return 0 if update(args.commit, args.pin)["ok"] else 1
        elif args.cmd == "save-patches":
            save_patches()
        elif args.cmd == "test":
            smoke_test()
    except (SmaError, subprocess.CalledProcessError) as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
