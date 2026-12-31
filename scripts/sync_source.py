#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
以「GitHub 上的现有资产」为准，同步生成 source.json（主线逻辑）。

数据来源（两处都会扫描）：
  1. 所有 Release 的 .ipa 资产（含网页手动上传/删除/替换的）——主存储，大文件放这里；
  2. 仓库 ipas/ 目录里的 .ipa（小文件可直接放进仓库，走 raw 链接）。

同步策略：
  - 上一次 source.json 里已有、且 size 未变的资产 → 直接复用记录，不重复下载；
  - 新资产 / 体积变化 / 手动改过的资产 → Release 资产先用 HTTP Range 只读 ZIP 中央目录 +
    Info.plist + 图标（几十 KB，免整包下载）；Range 不可用时才回退为整包 API 下载解析。
    仓库里的文件直接本地解析；
  - 本次通过直链新下载的 IPA（--new-ipa 指向本地文件）→ 直接解析本地文件，免二次下载；
  - Release 或仓库里已经不存在的版本 → 自动从 source.json 中移除（历史版本跟随资产存在）。
图标仍输出到 icons/，source.json / icons/ 由 workflow 提交回仓库。

用法：
  python3 scripts/sync_source.py --config config/source.config.json --out source.json \
      --icons icons --metadata metadata --ipas ipas [--new-ipa incoming/xxx.ipa]
环境变量：GH_TOKEN / GITHUB_TOKEN、GITHUB_REPOSITORY、PROXY_BASE_URL
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import generate_source as gs

UA = "ipa-source-sync/1.0"


class RangeNotSupported(Exception):
    pass


class HttpRangeReader:
    """把支持 HTTP Range 的远程文件包装成 zipfile 可用的只读随机访问对象。
    只按 zip 结构需要发小范围请求（EOCD/中央目录/Info.plist/图标），不会整包下载。"""

    def __init__(self, url: str, size: int, timeout: int = 60):
        self.url = url
        self.size = int(size)
        self.pos = 0
        self.timeout = timeout

    def _fetch(self, start: int, end: int) -> bytes:
        req = urllib.request.Request(
            self.url,
            headers={"Range": f"bytes={start}-{end}", "User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            if resp.status != 206:
                raise RangeNotSupported(f"HTTP {resp.status}（服务器未按 Range 返回）")
            data = resp.read()
        want = end - start + 1
        if len(data) != want:
            raise RangeNotSupported(f"Range 返回长度不符: {len(data)} != {want}")
        return data

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            new = offset
        elif whence == 1:
            new = self.pos + offset
        elif whence == 2:
            new = self.size + offset
        else:
            raise ValueError("invalid whence")
        if new < 0:
            raise ValueError("negative seek position")
        self.pos = new
        return self.pos

    def read(self, size: int = -1) -> bytes:
        if self.pos >= self.size:
            return b""
        if size is None or size < 0:
            size = self.size - self.pos
        size = min(size, self.size - self.pos)
        if size == 0:
            return b""
        data = self._fetch(self.pos, self.pos + size - 1)
        self.pos += len(data)
        return data

    def close(self) -> None:  # zipfile 可能调用
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def parse_remote_ipa(url: str, size: int) -> dict:
    """用 HTTP Range 远程读取 IPA 的 zip 目录并解析 Info.plist 与图标（不下载整个文件）。"""
    if not url or size <= 0:
        raise RangeNotSupported("缺少可用的 download URL 或 size")
    reader = HttpRangeReader(url, size)
    with zipfile.ZipFile(reader) as zf:
        return gs.parse_zip(zf, "remote.ipa")


def api_get(url: str, token: str):
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_release_assets(repo: str, token: str) -> list[dict]:
    """分页拉取全部 Release 里的 .ipa 资产（跳过草稿 Release）。"""
    assets: list[dict] = []
    page = 1
    while page <= 30:  # 上限 3000 个 Release，防失控
        data = api_get(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", token)
        if not isinstance(data, list) or not data:
            break
        for rel in data:
            if rel.get("draft"):
                continue
            tag = rel.get("tag_name") or ""
            for asset in rel.get("assets") or []:
                name = asset.get("name") or ""
                if not name.lower().endswith(".ipa"):
                    continue
                assets.append(
                    {
                        "tag": tag,
                        "name": name,
                        "size": int(asset.get("size") or 0),
                        "updated_at": asset.get("updated_at") or "",
                        "api_url": asset.get("url") or "",
                        "browser_download_url": asset.get("browser_download_url") or "",
                    }
                )
        if len(data) < 100:
            break
        page += 1
    return assets


def download_asset(api_url: str, token: str, dest: Path, timeout: int = 600) -> None:
    """用 GitHub API 的 asset URL 下载（私有/公开仓库都能用，自动跟随 302 到 objects.githubusercontent.com）。"""
    req = urllib.request.Request(
        api_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh, length=1024 * 256)


def reuse_entry(bundle_id: str, app_name: str, pv: dict, size: int, canonical: str, priority: int = 0) -> dict:
    return {
        "bundleIdentifier": bundle_id,
        "priority": priority,
        "name": app_name,
        "version": str(pv.get("version", "0")),
        "buildVersion": str(pv.get("buildVersion", "")),
        "minOSVersion": str(pv.get("minOSVersion", "")),
        "date": gs.iso_utc(pv.get("date") or "1970-01-01T00:00:00Z"),
        "size": size,
        "download": canonical,
        "localizedDescription": pv.get("localizedDescription"),
        "version_entry": pv,
        "iconBytes": None,
    }


def new_entry(info: dict, canonical: str, size: int, date: str, priority: int = 0) -> dict:
    return {
        "bundleIdentifier": info["bundleIdentifier"],
        "priority": priority,
        "name": info["name"],
        "version": info["version"],
        "buildVersion": info["buildVersion"],
        "minOSVersion": info["minOSVersion"],
        "date": date,
        "size": size,
        "download": canonical,
        "iconBytes": info.get("iconBytes"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="从 Releases + ipas 目录同步生成 AltSource v2 源 JSON")
    ap.add_argument("--config", default="config/source.config.json")
    ap.add_argument("--out", default="source.json")
    ap.add_argument("--icons", default="icons")
    ap.add_argument("--metadata", default="metadata")
    ap.add_argument("--ipas", default="ipas")
    ap.add_argument("--new-ipa", default="", help="本次刚下载的本地 IPA 路径（免二次下载）")
    ap.add_argument("--repo", default="")
    ap.add_argument("--proxy-base", default="")
    ap.add_argument("--token", default="")
    args = ap.parse_args()

    config = gs.load_json(Path(args.config), {})
    repo = gs.resolve_repo(args.repo, config)
    proxy = gs.resolve_proxy(args.proxy_base, config)
    token = args.token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not repo or "/" not in repo:
        gs.log("!! config 里缺少有效的 repo（形如 owner/repo）")
        return 1
    if not proxy.startswith("http"):
        gs.log("!! config 里缺少有效的 proxyBaseURL")
        return 1
    if not token:
        gs.log("!! 缺少 GH_TOKEN / GITHUB_TOKEN 环境变量")
        return 1

    branch = str(config.get("branch", "main")).strip("/") or "main"
    out_path = Path(args.out)
    prev_source = gs.load_json(out_path, {})

    # 上一次 source.json 的索引：downloadURL -> (bundleId, appName, versionEntry)
    prev_map: dict[str, tuple[str, str, dict]] = {}
    for app in prev_source.get("apps") or []:
        if not isinstance(app, dict):
            continue
        for v in app.get("versions") or []:
            if isinstance(v, dict) and v.get("downloadURL"):
                prev_map[v["downloadURL"]] = (
                    app.get("bundleIdentifier", ""),
                    app.get("name", ""),
                    v,
                )

    new_ipa_path = Path(args.new_ipa) if args.new_ipa else None
    if new_ipa_path and not new_ipa_path.is_file():
        new_ipa_path = None

    entries: list[dict] = []
    now = gs.now_iso()

    # ---------- 1) Release 资产 ----------
    assets = list_release_assets(repo, token)
    gs.log(f"Release 共发现 {len(assets)} 个 .ipa 资产")
    used_new_ipa = False
    for a in assets:
        tag_q = urllib.parse.quote(a["tag"], safe="")
        name_q = urllib.parse.quote(a["name"], safe="")
        canonical = f"dl/{tag_q}/{name_q}"
        url = gs.make_download_url(proxy, canonical)
        size = int(a["size"])
        prev = prev_map.get(url)
        local = None
        if new_ipa_path and new_ipa_path.name == a["name"] and new_ipa_path.stat().st_size == size:
            local = new_ipa_path

        if prev and int(prev[2].get("size") or 0) == size and local is None:
            entries.append(reuse_entry(prev[0], prev[1], prev[2], size, canonical))
            gs.log(f"  = 复用 {a['name']} v{prev[2].get('version')}")
            continue

        if local is not None:
            try:
                info = gs.parse_ipa(local)
            except Exception as exc:  # noqa: BLE001
                gs.log(f"  ! 本地新 IPA 解析失败，跳过 {a['name']}: {exc}")
                continue
            date = now
            used_new_ipa = True
            gs.log(f"  + 解析新 IPA（本地）{a['name']}")
        else:
            info = None
            # 优先 Range 远程 ZIP 解析：只拉几十 KB（中央目录 + Info.plist + 图标）
            remote_url = a.get("browser_download_url") or ""
            if remote_url:
                try:
                    info = parse_remote_ipa(remote_url, size)
                    gs.log(f"  ⚡ Range 远程解析 {a['name']}（免整包下载）")
                except Exception as exc:  # noqa: BLE001
                    gs.log(f"  · 远程 Range 解析不可用（{exc}），回退整包下载")
                    info = None
            if info is None:
                gs.log(f"  ↓ 下载并解析变更资产 {a['name']} ({size} bytes)")
                tmp_fd, tmp_name = tempfile.mkstemp(prefix="sync-", suffix=".ipa")
                os.close(tmp_fd)
                tmp = Path(tmp_name)
                try:
                    download_asset(a["api_url"] or remote_url, token, tmp)
                    info = gs.parse_ipa(tmp)
                except Exception as exc:  # noqa: BLE001
                    gs.log(f"  ! 解析失败，跳过 {a['name']}: {exc}")
                    continue
                finally:
                    tmp.unlink(missing_ok=True)
            try:
                date = gs.iso_utc(a["updated_at"]) if a["updated_at"] else now
            except Exception:  # noqa: BLE001
                date = now
        entries.append(new_entry(info, canonical, size, date))

    if new_ipa_path and not used_new_ipa:
        gs.log(f"  ! 提示：--new-ipa {new_ipa_path} 未匹配到 Release 资产（可能上传失败或文件名不一致）")

    # ---------- 2) 仓库 ipas/ 目录里的 .ipa（小文件） ----------
    ipas_dir = Path(args.ipas)
    if ipas_dir.is_dir():
        repo_files = sorted(p for p in ipas_dir.rglob("*.ipa") if p.is_file() and not p.name.startswith("."))
        if repo_files:
            gs.log(f"仓库目录 {ipas_dir}/ 发现 {len(repo_files)} 个 .ipa")
        for p in repo_files:
            rel = p.as_posix().lstrip("/")
            if rel.startswith("./"):
                rel = rel[2:]
            qpath = "/".join(urllib.parse.quote(part, safe="") for part in rel.split("/"))
            canonical = f"raw/{repo}/{branch}/{qpath}"
            url = gs.make_download_url(proxy, canonical)
            size = p.stat().st_size
            prev = prev_map.get(url)
            if prev and int(prev[2].get("size") or 0) == size:
                entries.append(reuse_entry(prev[0], prev[1], prev[2], size, canonical, priority=-1))
                gs.log(f"  = 复用仓库文件 {rel}")
                continue
            try:
                info = gs.parse_ipa(p)
            except Exception as exc:  # noqa: BLE001
                gs.log(f"  ! 解析失败，跳过仓库文件 {rel}: {exc}")
                continue
            entries.append(new_entry(info, canonical, size, gs.file_date(p), priority=-1))
            gs.log(f"  + 解析仓库文件 {rel} -> {info['bundleIdentifier']} v{info['version']}")

    # ---------- 3) 聚合输出 ----------
    source = gs.assemble_source(
        entries,
        config=config,
        prev_source=prev_source,
        icons_dir=Path(args.icons),
        metadata_dir=Path(args.metadata),
        repo=repo,
        proxy=proxy,
        keep_prev=False,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    gs.log(f"source.json 已更新：{len(source.get('apps', []))} 个应用 / {sum(len(a['versions']) for a in source.get('apps', []))} 个版本")
    for a in source.get("apps", []):
        gs.log(f"  - {a['name']} ({a['bundleIdentifier']}) v{a['version']} build {a.get('buildVersion', '-')} 版本数={len(a['versions'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
