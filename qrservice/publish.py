"""Публикация каталога dist/ на GitHub Pages (ветка gh-pages) через git.

Почему git, а не REST API: force-push одной ветки — это одна операция вместо
N запросов «создать/обновить файл», и она одинаково работает в Actions и на
Windows-машине без установленного gh.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

TOKEN_PLACEHOLDER = "***"


def _remote(repo: str, token: str) -> str:
    """owner/repo -> https URL с токеном; URL или локальный путь — как есть."""
    if "://" in repo:
        base = repo
    elif re.match(r"^[A-Za-z]:[\\/]", repo) or repo.startswith(("/", "./", "../")):
        return repo                       # локальный путь: проверка, зеркало на диск
    else:
        base = f"https://github.com/{repo}.git"
    if token and base.startswith("https://") and "@" not in base.split("/")[2]:
        base = base.replace("https://", f"https://x-access-token:{token}@", 1)
    return base


def _run(args: list[str], cwd: Path) -> tuple[int, str]:
    # Без интерактива: git не должен ждать ввода пароля в фоновой задаче —
    # такой «висящий» прогон планировщик считает работающим до лимита времени.
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    res = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                         timeout=180, env=env)
    out = (res.stdout or "") + (res.stderr or "")
    return res.returncode, out.strip()


def _publish_git(dist: Path, repo: str, branch: str = "gh-pages", token: str = "",
                 message: str = "refresh") -> bool:
    """Публикация через git: init → commit → force-push одной ветки."""
    if not repo or ("/" not in repo and "\\" not in repo and "://" not in repo):
        print("[publish] не задан репозиторий (publish.repo или PUBLISH_REPO)", file=sys.stderr)
        return False
    if not (dist / "index.html").exists():
        print("[publish] в dist/ нет index.html", file=sys.stderr)
        return False

    url = _remote(repo, token)
    if url.startswith("https://") and "@" not in url.split("/")[2]:
        print("[publish] нет токена (GITHUB_TOKEN)", file=sys.stderr)
        return False
    steps = [
        ["git", "init", "-q"],
        ["git", "checkout", "-q", "-B", branch],
        ["git", "add", "-A"],
        ["git", "-c", "user.email=bot@users.noreply.github.com",
         "-c", "user.name=qrservice", "commit", "-q", "-m", message, "--allow-empty"],
        ["git", "push", "-q", "--force", url, f"{branch}:{branch}"],
    ]
    for cmd in steps:
        code, out = _run(cmd, dist)
        if code != 0:
            out = out.replace(token or "\x00", TOKEN_PLACEHOLDER)
            print(f"[publish] ошибка: {out[:400]}", file=sys.stderr)
            return False
    print(f"[publish] выложено: {repo} ({branch})", flush=True)
    return True


def publish(dist: Path, repo: str, branch: str = "gh-pages", token: str = "",
            message: str = "refresh") -> bool:
    """Публикует dist: сначала через git, при обрыве TLS — через GitHub API.

    В сетях с DPI `git push` к github.com падает с «Recv failure: Connection was
    reset», хотя REST API в тот же момент работает. Поэтому дороги две и они
    независимы: сначала быстрый push, затем API (blob → tree → commit → ref).
    """
    if not repo or ("/" not in repo and "\\" not in repo and "://" not in repo):
        print("[publish] не задан репозиторий (publish.repo или PUBLISH_REPO)", file=sys.stderr)
        return False
    if not (dist / "index.html").exists():
        print("[publish] в dist/ нет index.html", file=sys.stderr)
        return False

    # Порядок дорог: сначала API (лёгкие HTTPS-запросы к api.github.com — их DPI
    # пропускает чаще), затем git push. У вас стабильно режется именно push.
    if not ("://" in repo and not repo.startswith("https://")):
        print("[publish] публикую через GitHub API", flush=True)
        from .ghapi import publish_via_api

        # DPI режет GitHub волнами по 20–40 минут, поэтому попытки разнесены:
        # ~0 с, 30 с, 90 с, 4 мин, 8 мин — короткое окно блокировки переживаем.
        for attempt, pause in enumerate((0, 30, 90, 240, 480), start=1):
            if attempt > 1:
                print(f"[publish] пауза {pause} с перед попыткой {attempt}", flush=True)
                time.sleep(pause)
            if publish_via_api(dist, repo, branch, token, message):
                return True
            print(f"[publish] API-попытка {attempt} не удалась", flush=True)

    for attempt in (1, 2):
        if _publish_git(dist, repo, branch, token, message):
            return True
        print(f"[publish] git-попытка {attempt} не удалась", flush=True)
        time.sleep(5)

    return False
