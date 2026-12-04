"""Публикация статики в ветку GitHub через Data API — без git.

Зачем: в сетях с DPI `git push` рвётся на TLS («Recv failure: Connection was
reset»), хотя REST API к api.github.com работает.

Ключевая оптимизация: SHA1 git-blob считается локально, поэтому загружаются только
изменившиеся файлы (обычно 2–3 из 44). Иначе GitHub отвечает вторичным лимитом
(403 secondary rate limit) на пачку из десятков blob-запросов.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.github.com"
UA = "proxy-qr-publisher"
MAX_FILE = 5 * 1024 * 1024

_TMP = Path(tempfile.mkdtemp(prefix="ghapi-"))
_RC: Path | None = None


def _curl_exe() -> str | None:
    """Системный curl (второй TLS-стек рядом с OpenSSL из urllib)."""
    if os.name == "nt":
        native = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
        if native.exists():
            return str(native)
    return shutil.which("curl")


def _curl_rc(token: str) -> Path | None:
    """Конфиг curl с заголовками: токен не попадает в командную строку."""
    global _RC
    exe = _curl_exe()
    if not exe:
        return None
    if _RC is None:
        rc = _TMP / "curl.rc"
        rc.write_text(
            "silent\nshow-error\nmax-time = 45\n"
            f'header = "Authorization: token {token}"\n'
            'header = "Accept: application/vnd.github+json"\n'
            'header = "X-GitHub-Api-Version: 2022-11-28"\n'
            'header = "Content-Type: application/json"\n'
            f'header = "User-Agent: {UA}"\n',
            encoding="utf-8")
        _RC = rc
    return _RC


def _curl_call(method: str, url: str, token: str, payload: dict | None) -> dict:
    exe = _curl_exe()
    rc = _curl_rc(token)
    if not exe or not rc:
        raise GitHubError("curl недоступен")
    cmd = [exe, "--config", str(rc), "-X", method, "-w", "\n<<<HTTP:%{http_code}>>>"]
    if payload is not None:
        body = _TMP / "body.json"
        body.write_text(json.dumps(payload), encoding="utf-8")
        cmd += ["--data-binary", "@" + str(body)]
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    raw = res.stdout or ""
    code = ""
    if "<<<HTTP:" in raw:
        raw, _, tail = raw.partition("\n<<<HTTP:")
        code = tail.replace(">>>", "").strip()
    out = raw.strip()
    if res.returncode != 0:
        raise GitHubError(f"curl rc={res.returncode} {(res.stderr or '')[:140]}")
    if code and not code.startswith("2"):
        raise GitHubError(f"{method} {url} -> {code} {out[:160]}")
    return json.loads(out) if out else {}


class GitHubError(RuntimeError):
    pass


def _call(method: str, path: str, token: str, payload: dict | None = None,
          timeout: float = 40) -> dict:
    url = path if path.startswith("http") else API + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": UA,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "ignore")
            return json.loads(body) if body.strip() else {}
    except Exception as first:                     # noqa: BLE001
        if isinstance(first, urllib.error.HTTPError):
            detail = f"{first.code} {first.read().decode('utf-8', 'ignore')[:160]}"
        else:
            detail = f"{type(first).__name__}: {first}"
        # Второй TLS-стек: DPI обычно режет один и тот же хендшейк, но не оба.
        try:
            return _curl_call(method, url, token, payload)
        except Exception as second:                # noqa: BLE001
            raise GitHubError(f"{method} {path} -> urllib: {detail} | curl: {second}") from second


def blob_sha(data: bytes) -> str:
    """SHA1, которым git (и GitHub) адресует blob."""
    return hashlib.sha1(f"blob {len(data)}\0".encode("utf-8") + data).hexdigest()


TEXT_SUFFIXES = (".html", ".svg", ".txt", ".json", ".css", ".js", ".nojekyll")


def _normalized(rel: str, data: bytes) -> bytes:
    """Приводит текст к LF — так его хранит git, иначе SHA не сходится.

    На Windows write_text переводит \\n в \\r\\n, а git при коммите нормализует
    обратно в LF. Сравнение «сырых» байтов давало расхождение по всем файлам, и
    публикация заново загружала 3181 файл вместо трёх.
    """
    if rel.endswith(TEXT_SUFFIXES) or rel == ".nojekyll":
        return data.replace(b"\r\n", b"\n")
    return data


def _files(dist: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for path in sorted(dist.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(dist).as_posix()
        if rel.startswith(".git/") or "/.git/" in rel:
            continue
        data = path.read_bytes()
        if len(data) <= MAX_FILE:
            out.append((rel, data))
    return out


def publish_via_api(dist: Path, repo: str, branch: str, token: str,
                    message: str = "refresh") -> bool:
    """Выкладывает изменившиеся файлы dist в ветку branch репозитория owner/repo."""
    if not repo or "/" not in repo:
        print(f"[api-publish] неверный репозиторий: {repo!r}", flush=True)
        return False
    if not token:
        print("[api-publish] нет токена", flush=True)
        return False
    files = _files(dist)
    if not files:
        print("[api-publish] в dist нет файлов", flush=True)
        return False

    # 1. Текущее состояние ветки: коммит и карта path -> blob sha
    try:
        ref = _call("GET", f"/repos/{repo}/git/ref/heads/{branch}", token)
        parent = ref["object"]["sha"]
        tree = _call("GET", f"/repos/{repo}/git/trees/{parent}?recursive=1", token)
    except GitHubError as exc:
        print(f"[api-publish] ветка {branch} недоступна: {exc}", flush=True)
        return False

    remote = {t["path"]: t["sha"] for t in tree.get("tree", []) if t.get("type") == "blob"}

    # 2. Только реально изменившиеся файлы: SHA1 считается локально по LF-байтам
    local = {rel: _normalized(rel, data) for rel, data in files}
    changed = [(rel, data) for rel, data in local.items() if remote.get(rel) != blob_sha(data)]

    # 2б. Удаление мусора: файлы в наших каталогах, которых локально больше нет
    # (раньше в qr/ накапливались коды от тысяч разных нод — 3000+ файлов).
    dirs = {rel.rsplit("/", 1)[0] for rel in local if "/" in rel}
    doomed = [p for p in remote
              if "/" in p and p.rsplit("/", 1)[0] in dirs and p not in local]
    print(f"[api-publish] файлов {len(local)}, изменилось {len(changed)}, "
          f"к удалению {len(doomed)}", flush=True)
    if not changed and not doomed:
        print("[api-publish] изменений нет — ветка уже актуальна", flush=True)
        return True

    # 3. Blob'ы по одному с паузой: пачка запросов ловит secondary rate limit
    entries: list[dict] = []
    for i, (rel, data) in enumerate(changed):
        sha = ""
        for attempt in (1, 2, 3):
            try:
                body = _call("POST", f"/repos/{repo}/git/blobs", token, {
                    "content": base64.b64encode(data).decode("ascii"),
                    "encoding": "base64",
                })
                sha = body["sha"]
                break
            except GitHubError as exc:
                # Крупные blob'ы DPI рвёт на середине: повторяем, а не сдаёмся
                print(f"[api-publish] blob {rel} ({len(data)} б) попытка {attempt}: "
                      f"{str(exc)[:120]}", flush=True)
                if attempt == 3:
                    return False
                time.sleep(3 * attempt)
        entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": sha})
        if i < len(changed) - 1:
            time.sleep(0.25)

    # 4. Дерево, коммит, ссылка
    try:
        tree_entries = list(entries)
        tree_entries += [{"path": p, "mode": "100644", "type": "blob", "sha": None}
                         for p in doomed]
        new_tree = _call("POST", f"/repos/{repo}/git/trees", token,
                         {"base_tree": tree["sha"], "tree": tree_entries})
        commit = _call("POST", f"/repos/{repo}/git/commits", token,
                       {"message": message, "tree": new_tree["sha"], "parents": [parent]})
        _call("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", token,
              {"sha": commit["sha"], "force": True})
    except GitHubError as exc:
        print(f"[api-publish] коммит/ссылка не обновились: {exc}", flush=True)
        return False

    print(f"[api-publish] выложено файлов: {len(entries)} → {repo}:{branch} "
          f"({commit['sha'][:8]})", flush=True)
    return True
