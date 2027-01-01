#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPA 源生成核心库（AltSource v2，AltStore / SideStore / LiveContainer 通用）。

两种用法：
  1) 直接运行（本地目录模式，兼容旧流程）：
       python3 scripts/generate_source.py --config config/source.config.json --ipas ipas ...
     扫描 ipas/ 下的 .ipa → 解析 → 生成 source.json + icons/ + dist/assets.json。
  2) 被 scripts/sync_source.py / scripts/fetch_ipa.py 作为库导入：
     解析 IPA（parse_ipa）、拼装 source.json（assemble_source）等。

依赖：Python 3.9+ 标准库；Pillow 可选（图标转 PNG / 缩放 / 生成占位图）。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    HAVE_PIL = True
except Exception:  # Pillow 可选
    HAVE_PIL = False


# ----------------------------------------------------------------------------- 基础工具
def log(msg: str) -> None:
    print(msg, flush=True)


def safe_name(text: str) -> str:
    """把任意字符串变成可安全用于文件名/URL 的名称。"""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text)).strip("._") or "app"


def version_key(value: str) -> tuple:
    """自然排序版本号：'1.10.0' > '1.9.0'，避免字符串比较把 '9' 排到 '41' 前面。"""
    parts = re.split(r"[.\-+_]", str(value or ""))
    key = []
    for p in parts:
        if p.isdigit():
            key.append((0, int(p)))
        else:
            key.append((1, p.lower()))
    return tuple(key)


def normalize_tint(value: str | None, fallback: str = "#0A84FF") -> str:
    v = (str(value) if value is not None else "").strip()
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", v):
        return v.upper()
    if re.fullmatch(r"#[0-9A-Fa-f]{8}", v):
        return v.upper()
    if re.fullmatch(r"[0-9A-Fa-f]{6}", v):
        return "#" + v.upper()
    return fallback


def iso_utc(dt: datetime | str) -> str:
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def bj_time_text(iso: str) -> str:
    """把 UTC ISO 时间转成北京时间展示串（YYYY-MM-DD HH:MM）；解析失败时原样返回。"""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(iso)


def file_date(path: Path) -> str:
    """取该文件最近一次 git commit 的时间；不在 git 仓库或未提交时退回文件 mtime。
    用 commit 时间而不是当前时间，保证重复构建时 source.json 稳定不变。"""
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", path.as_posix()],
            capture_output=True, text=True, timeout=20,
        )
        if out.returncode == 0 and out.stdout.strip():
            return iso_utc(out.stdout.strip())
    except Exception:
        pass
    ts = path.stat().st_mtime
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path, default):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def resolve_repo(arg: str, config: dict) -> str:
    return (
        (arg or "").strip().strip("/")
        or os.environ.get("GITHUB_REPOSITORY", "").strip().strip("/")
        or str(config.get("repo", "")).strip().strip("/")
    )


def resolve_proxy(arg: str, config: dict) -> str:
    return (
        (arg or "").strip().rstrip("/")
        or os.environ.get("PROXY_BASE_URL", "").strip().rstrip("/")
        or str(config.get("proxyBaseURL", "")).strip().rstrip("/")
    )


def make_download_url(proxy: str, download: str) -> str:
    """把规范路径（releases/download/tag/file 或 raw/owner/repo/branch/path）拼成代理 URL。"""
    d = str(download or "")
    if re.match(r"^https?://", d):
        return d
    return f"{proxy.rstrip('/')}/{d.lstrip('/')}"


def asset_file_name(info: dict) -> str:
    """Release 资产统一命名：<bundleId>-<version>[-<build>].ipa（纯 ASCII，避免被 GitHub 清洗）。"""
    base = f"{safe_name(info['bundleIdentifier'])}-{safe_name(info['version'])}"
    if info.get("buildVersion"):
        base += f"-{safe_name(info['buildVersion'])}"
    return base + ".ipa"


# ----------------------------------------------------------------------------- 图片处理
def image_size(data: bytes) -> tuple[int, int]:
    """不依赖 Pillow 读取 PNG / JPEG 宽高。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return w, h
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg = int.from_bytes(data[i + 2:i + 4], "big")
            i += 2 + seg
    return 0, 0


def find_icon_bytes(zf: zipfile.ZipFile, app_dir: str, names: list[str]) -> bytes | None:
    """在 IPA 里找最大的图标（AppIcon*.png / Icon*.png / iTunesArtwork）。"""
    depth = app_dir.count("/")
    candidates: list[str] = []
    for n in names:
        base = n.rsplit("/", 1)[-1]
        low = base.lower()
        if n.startswith(app_dir) and n.count("/") == depth:
            if low.startswith(("appicon", "icon")) and low.endswith((".png", ".jpg", ".jpeg")):
                candidates.append(n)
        elif "/" not in n and low.startswith("itunesartwork"):
            candidates.append(n)

    best: tuple[int, int, str] | None = None
    for n in candidates:
        try:
            data = zf.read(n)
        except Exception:
            continue
        if len(data) > 8 * 1024 * 1024:  # 图标不会这么大，跳过异常文件
            continue
        w, h = image_size(data)
        area = w * h if w * h > 0 else 64 * 64
        score = (area, 1 if data[:8] == b"\x89PNG\r\n\x1a\n" else 0, n)
        if best is None or score[:2] > best[:2]:
            best = score
    if not best:
        return None
    try:
        return zf.read(best[2])
    except Exception:
        return None


# 最后的兜底：没有 Pillow、IPA 里也没带 PNG 图标时使用的纯色方块 PNG（64x64，蓝色）
FALLBACK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAATklEQVR42u3PQQkAAAgEsHub294awbcwWIGlel6LgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgMBlAfRj0WnVBVDNAAAAAElFTkSuQmCC"
)


def make_placeholder(name: str, tint: str) -> bytes | None:
    """Pillow 可用时生成一个带首字母的占位图标。"""
    if not HAVE_PIL:
        return None
    size = 512
    rgb = tuple(int(tint.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=110, fill=rgb + (255,))
    letter = next((c.upper() for c in name if c.isalnum()), "A")
    font = None
    for loader in (
        lambda: ImageFont.load_default(size=260),
        lambda: ImageFont.load_default(),
    ):
        try:
            font = loader()
            break
        except Exception:
            continue
    if font is not None:
        box = draw.textbbox((0, 0), letter, font=font)
        tw, th = box[2] - box[0], box[3] - box[1]
        draw.text(((size - tw) / 2 - box[0], (size - th) / 2 - box[1]), letter, font=font, fill=(255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def write_icon(icon_bytes: bytes | None, app_name: str, tint: str, out_path: Path) -> bool:
    """把图标统一写为 512x512 PNG（有 Pillow）或原样写出 PNG。找不到图标则生成占位图。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if icon_bytes:
        is_png = icon_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        if HAVE_PIL:
            try:
                img = Image.open(io.BytesIO(icon_bytes)).convert("RGBA")
                img = ImageOps.fit(img, (512, 512), method=Image.LANCZOS)
                img.save(out_path, "PNG", optimize=True)
                return True
            except Exception as exc:
                log(f"  ! 图标转换失败({exc})，尝试原样保存")
        if is_png:
            out_path.write_bytes(icon_bytes)
            return True
    placeholder = make_placeholder(app_name, tint)
    out_path.write_bytes(placeholder if placeholder else FALLBACK_PNG)
    return True


# ----------------------------------------------------------------------------- IPA 解析
def parse_zip(zf, fallback_name: str) -> dict:
    """从已打开的 zip（本地文件或远程 Range 读取器）解析 Info.plist 与图标。"""
    names = zf.namelist()
    app_dir = None
    info = None
    for n in names:
        parts = n.split("/")
        if len(parts) == 3 and parts[0] == "Payload" and parts[1].endswith(".app") and parts[2] == "Info.plist":
            app_dir = f"Payload/{parts[1]}/"
            info = plistlib.loads(zf.read(n))
            break
    if info is None or app_dir is None:
        raise ValueError("IPA 结构异常：找不到 Payload/*.app/Info.plist")

    bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
    if not bundle_id:
        raise ValueError("Info.plist 缺少 CFBundleIdentifier")

    name = info.get("CFBundleDisplayName") or info.get("CFBundleName") or fallback_name
    version = str(info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") or "1.0").strip()
    build = str(info.get("CFBundleVersion") or "").strip()
    min_os = str(info.get("MinimumOSVersion") or "").strip()
    icon = find_icon_bytes(zf, app_dir, names)

    return {
        "bundleIdentifier": bundle_id,
        "name": str(name),
        "version": version,
        "buildVersion": build,
        "minOSVersion": min_os,
        "iconBytes": icon,
    }


def parse_ipa(path: Path) -> dict:
    """读取本地 IPA 里的 Info.plist 和图标，返回基础信息。解析失败抛异常。"""
    with zipfile.ZipFile(path) as zf:
        return parse_zip(zf, path.stem)


# ----------------------------------------------------------------------------- 组装 source.json
def assemble_source(
    entries: list[dict],
    *,
    config: dict,
    prev_source: dict,
    icons_dir: Path,
    metadata_dir: Path,
    repo: str,
    proxy: str,
    keep_prev: bool = False,
) -> dict:
    """
    把“版本条目”聚合成 AltSource v2 源 JSON。

    entry 字段：
      bundleIdentifier, name, version, buildVersion, minOSVersion, date, size,
      download（规范路径或完整 URL）, iconBytes(可选), localizedDescription(可选),
      version_entry(可选，旧 source.json 里的版本对象，用于继承额外字段), meta(可选，按 IPA 文件名命中的覆盖项)
    """
    defaults = config.get("defaults") or {}
    branch = config.get("branch", "main").strip("/") or "main"
    icons_subdir = str(config.get("iconsDir", "icons")).strip("/") or "icons"
    repo = repo.strip("/")
    proxy = proxy.rstrip("/")

    prev_apps = {
        a.get("bundleIdentifier"): a
        for a in (prev_source.get("apps") or [])
        if isinstance(a, dict) and a.get("bundleIdentifier")
    }

    grouped: dict[str, list[dict]] = {}
    for e in entries:
        grouped.setdefault(e["bundleIdentifier"], []).append(e)

    # 目录模式：保留历史版本（即便 ipas/ 里的旧 IPA 已删除，历史版本条目继续保留）
    if keep_prev:
        for bundle_id, items in grouped.items():
            prev_app = prev_apps.get(bundle_id) or {}
            have = {make_download_url(proxy, it["download"]) for it in items}
            for pv in prev_app.get("versions", []):
                if not isinstance(pv, dict) or not pv.get("downloadURL"):
                    continue
                if pv["downloadURL"] in have:
                    continue
                items.append(
                    {
                        "bundleIdentifier": bundle_id,
                        "name": prev_app.get("name") or bundle_id,
                        "version": str(pv.get("version", "0")),
                        "buildVersion": str(pv.get("buildVersion", "")),
                        "minOSVersion": str(pv.get("minOSVersion", "")),
                        "date": iso_utc(pv.get("date") or "1970-01-01T00:00:00Z"),
                        "size": int(pv.get("size") or 0),
                        "download": pv["downloadURL"],
                        "localizedDescription": pv.get("localizedDescription"),
                        "version_entry": pv,
                        "iconBytes": None,
                    }
                )

    apps_out: list[dict] = []
    keep_icons: set[str] = set()

    for bundle_id, items in grouped.items():
        def sort_key(it):
            # 日期优先；日期相同优先 Release 资产（priority=0）而不是仓库文件（priority=-1）；再按版本号
            return (
                it["date"],
                int(it.get("priority", 0)),
                version_key(it["version"]),
                version_key(it.get("buildVersion", "")),
            )

        items.sort(key=sort_key, reverse=True)

        # 同一版本号 + build 只保留一条
        deduped, seen = [], set()
        for it in items:
            k = (it["version"], it.get("buildVersion", ""))
            if k in seen:
                continue
            seen.add(k)
            deduped.append(it)
        items = deduped

        # 元数据：(按 IPA 文件名命中的) < metadata/<bundleId>.json
        stem_meta: dict = {}
        for it in items:
            if it.get("meta"):
                stem_meta = {**it["meta"], **stem_meta}
        bundle_meta: dict = {}
        meta_path = metadata_dir / f"{bundle_id}.json"
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    bundle_meta = loaded
            except Exception as exc:
                log(f"  ! 读取元数据失败 {meta_path}: {exc}")
        meta = {**stem_meta, **bundle_meta}

        prev_app = prev_apps.get(bundle_id) or {}
        latest = items[0]
        name = str(meta.get("name") or prev_app.get("name") or latest.get("name") or bundle_id)
        tint = normalize_tint(meta.get("tintColor") or prev_app.get("tintColor") or defaults.get("tintColor"))

        # 图标：优先本次解析出的字节，其次保留已有文件，最后占位图
        icon_file = f"{safe_name(bundle_id)}.png"
        icon_path = icons_dir / icon_file
        icon_bytes = next((it.get("iconBytes") for it in items if it.get("iconBytes")), None)
        if icon_bytes is not None or not icon_path.is_file():
            write_icon(icon_bytes, name, tint, icon_path)
        keep_icons.add(icon_file)
        icon_url = f"{proxy}/raw/{repo}/{branch}/{icons_subdir}/{icon_file}"

        versions: list[dict] = []
        for it in items:
            base = dict(it.get("version_entry") or {})
            url = make_download_url(proxy, it["download"])
            desc = it.get("localizedDescription") or (
                f"{name} {it['version']}"
                + (f" (build {it['buildVersion']})" if it.get("buildVersion") else "")
            )
            ve = {
                "version": it["version"],
                **({"buildVersion": it["buildVersion"]} if it.get("buildVersion") else {}),
                "date": iso_utc(it["date"]),
                "localizedDescription": desc,
                "downloadURL": url,
                "size": int(it["size"]),
                **({"minOSVersion": it["minOSVersion"]} if it.get("minOSVersion") else {}),
            }
            for k, v in base.items():
                if k not in ve:
                    ve[k] = v
            versions.append(ve)

        if meta.get("versionDescription"):
            versions[0]["localizedDescription"] = str(meta["versionDescription"])

        latest_v = versions[0]
        app: dict = {
            "name": name,
            "bundleIdentifier": bundle_id,
            "developerName": meta.get("developerName")
            or prev_app.get("developerName")
            or defaults.get("developerName")
            or "Unknown Developer",
            # LC 不渲染 versionDate / versions[].date，把最新版本时间写进 subtitle 让界面可见
            "subtitle": meta.get("subtitle")
            or defaults.get("subtitle")
            or f"更新于 {bj_time_text(latest_v['date'])}",
            "localizedDescription": meta.get("localizedDescription")
            or prev_app.get("localizedDescription")
            or defaults.get("localizedDescription")
            or f"{name}，由 IPA 自动解析生成。",
            "iconURL": icon_url,
            "tintColor": tint,
            "category": meta.get("category") or prev_app.get("category") or defaults.get("category") or "utilities",
            "version": latest_v["version"],
            "versionDate": latest_v["date"],
            **({"buildVersion": latest_v["buildVersion"]} if latest_v.get("buildVersion") else {}),
            "size": latest_v["size"],
            "downloadURL": latest_v["downloadURL"],
            **({"minOSVersion": latest_v["minOSVersion"]} if latest_v.get("minOSVersion") else {}),
            "versions": versions,
        }
        screenshots = meta.get("screenshots") or prev_app.get("screenshots") or defaults.get("screenshots")
        if screenshots:
            app["screenshots"] = screenshots
        apps_out.append(app)

    # 清理不再存在的应用图标
    if icons_dir.is_dir():
        for f in icons_dir.iterdir():
            if f.is_file() and f.suffix.lower() == ".png" and f.name not in keep_icons:
                f.unlink()

    existing_bundles = [a["bundleIdentifier"] for a in apps_out]
    featured = [b for b in (config.get("featuredApps") or []) if b in existing_bundles]
    if not featured and apps_out and len(existing_bundles) <= 3:
        featured = existing_bundles

    source: dict = {
        "name": config.get("name") or "My IPA Source",
        "identifier": config.get("identifier") or f"com.{safe_name(repo.split('/')[0]).lower()}.ipasource",
        "subtitle": config.get("subtitle") or "",
        "description": config.get("description") or "",
        "iconURL": config.get("iconURL") or "",
        "headerURL": config.get("headerURL") or "",
        "website": config.get("website") or f"https://github.com/{repo}",
        "tintColor": normalize_tint(config.get("tintColor"), "#0A84FF"),
        "featuredApps": featured,
        "apps": apps_out,
        "news": [],
    }
    # 去掉空的可选字段，避免部分客户端对空字符串校验报错
    for k in ("subtitle", "description", "iconURL", "headerURL", "featuredApps"):
        if not source.get(k):
            source.pop(k, None)
    return source


# ----------------------------------------------------------------------------- 本地目录模式（兼容旧流程）
def build_local(args) -> int:
    config = load_json(Path(args.config), {})
    repo = resolve_repo(args.repo, config)
    proxy = resolve_proxy(args.proxy_base, config)
    release_tag = config.get("releaseTag", "apps")
    out_path = Path(args.out)
    icons_out = Path(args.icons)
    metadata_dir = Path(args.metadata)
    ipas_dir = Path(args.ipas)

    if not repo or "/" not in repo:
        log("!! config 里缺少有效的 repo（形如 owner/repo），或通过 --repo / GITHUB_REPOSITORY 传入")
        return 1
    if not proxy.startswith("http"):
        log("!! config 里缺少有效的 proxyBaseURL（Cloudflare 代理域名，如 https://ipa.example.com）")
        return 1

    prev_source = load_json(out_path, {})
    ipa_files = sorted(p for p in ipas_dir.rglob("*.ipa") if p.is_file() and not p.name.startswith("."))
    log(f"发现 {len(ipa_files)} 个 IPA：{[p.as_posix() for p in ipa_files]}")

    entries: list[dict] = []
    assets_manifest: list[dict] = []
    errors: list[str] = []
    used_assets: set[str] = set()

    for ipa in ipa_files:
        try:
            info = parse_ipa(ipa)
        except Exception as exc:
            errors.append(f"{ipa}: {exc}")
            log(f"  x 解析失败 {ipa}: {exc}")
            continue
        asset = asset_file_name(info)
        stem_meta = {}
        stem_meta_path = metadata_dir / f"{ipa.stem}.json"
        if stem_meta_path.is_file():
            try:
                stem_meta = json.loads(stem_meta_path.read_text(encoding="utf-8"))
            except Exception as exc:
                log(f"  ! 读取元数据失败 {stem_meta_path}: {exc}")
        entry = {
            "bundleIdentifier": info["bundleIdentifier"],
            "name": info["name"],
            "version": info["version"],
            "buildVersion": info["buildVersion"],
            "minOSVersion": info["minOSVersion"],
            "date": file_date(ipa),
            "size": ipa.stat().st_size,
            "download": f"dl/{release_tag}/{asset}",
            "iconBytes": info.get("iconBytes"),
            "meta": stem_meta or None,
        }
        entries.append(entry)
        if asset not in used_assets:
            used_assets.add(asset)
            assets_manifest.append({"source": str(ipa.resolve()), "asset": asset})
        log(f"  + {ipa.name} -> {info['bundleIdentifier']} v{info['version']} ({info['buildVersion'] or '-'}) {info['name']}")

    if errors:
        log("!! 有 IPA 解析失败，已中止（请修正或删除有问题的文件）")
        return 2

    source = assemble_source(
        entries,
        config=config,
        prev_source=prev_source,
        icons_dir=icons_out,
        metadata_dir=metadata_dir,
        repo=repo,
        proxy=proxy,
        keep_prev=True,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    manifest_path = Path(args.assets_manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(assets_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    log(f"已生成 {out_path}：{len(source.get('apps', []))} 个应用；待上传资产 {len(assets_manifest)} 个")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="从 IPA 生成 AltSource v2 源 JSON（本地目录模式）")
    ap.add_argument("--config", default="config/source.config.json")
    ap.add_argument("--ipas", default="ipas")
    ap.add_argument("--metadata", default="metadata")
    ap.add_argument("--out", default="source.json")
    ap.add_argument("--icons", default="icons")
    ap.add_argument("--assets-manifest", default="dist/assets.json")
    ap.add_argument("--repo", default="")
    ap.add_argument("--proxy-base", default="")
    args = ap.parse_args()
    return build_local(args)


if __name__ == "__main__":
    sys.exit(main())
