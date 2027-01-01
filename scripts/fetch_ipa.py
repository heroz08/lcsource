#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从直链（TG Bot 复制的 CDN 直链等）下载 IPA 到 incoming/<资产名>.ipa，
校验它是合法 IPA 并按统一规则命名，供后续 gh release upload 使用。

用法：
  python3 scripts/fetch_ipa.py --url "https://..." [--name "可选自定义文件名.ipa"] [--out-dir incoming]

输出：
  - 文件写到 incoming/<资产名>.ipa（incoming/ 已 gitignore）
  - 向 GITHUB_OUTPUT 写入 asset=<资产名>、path=<文件路径>、bundle=<包名>、version=<版本>
  - 终端打印一行 JSON 摘要
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path

import generate_source as gs

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def sanitize_custom_name(name: str) -> str:
    """用户指定文件名 → ASCII 安全的 .ipa 文件名（非 ASCII 字符会被替换）。"""
    stem = name.strip()
    if stem.lower().endswith(".ipa"):
        stem = stem[:-4]
    return gs.safe_name(stem) + ".ipa"


def _head_text(data: bytes, n: int = 80) -> str:
    return repr(data[:n].decode("utf-8", "replace"))


def download_and_verify(url: str, dest: Path, retries: int = 5, timeout: int = 120) -> tuple[dict, int]:
    """下载并校验 IPA；网络错误、被截断、返回网页/错误页、非 zip 等都可重试。

    返回 (parse_ipa 的 info, 文件字节数)。全部失败时 raise SystemExit。
    """
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", "")
                clen = (resp.headers.get("Content-Length") or "").strip()
                with open(dest, "wb") as fh:
                    shutil.copyfileobj(resp, fh, length=1024 * 256)
            size = dest.stat().st_size
            with open(dest, "rb") as fh:
                head = fh.read(200)

            if size == 0:
                raise ValueError(f"下载内容为空（HTTP {status}, Content-Type: {ctype or '-'}）")
            if clen.isdigit() and int(clen) != size:
                raise ValueError(f"下载不完整：{size}/{clen} 字节（HTTP {status}）")
            low = head.lstrip()[:10].lower()
            if low.startswith((b"<!doctype", b"<html", b"<?xml", b"{", b"[")):
                raise ValueError(
                    f"返回的不是 IPA 而是响应文本（HTTP {status}, Content-Type: {ctype or '-'}, "
                    f"{size} 字节, 开头: {_head_text(head)}）"
                )
            if head[:4] != b"PK\x03\x04":
                raise ValueError(
                    f"不是 ZIP 文件（HTTP {status}, Content-Type: {ctype or '-'}, "
                    f"{size} 字节, 开头: {_head_text(head, 16)}）"
                )
            info = gs.parse_ipa(dest)
            return info, size
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            print(f"下载/校验失败（第 {attempt}/{retries} 次）: {exc}", flush=True)
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < retries:
                delay = min(5 * attempt, 30)
                print(f"  {delay}s 后重试…", flush=True)
                time.sleep(delay)
    raise SystemExit(f"下载失败（已重试 {retries} 次）: {url} -> {last_err}")


def main() -> int:
    ap = argparse.ArgumentParser(description="从直链下载并校验 IPA")
    ap.add_argument("--url", required=True)
    ap.add_argument("--name", default="", help="可选自定义文件名（仅 ASCII 保留，其余替换成下划线）")
    ap.add_argument("--out-dir", default="incoming")
    ap.add_argument("--retries", type=int, default=int(os.environ.get("DOWNLOAD_RETRIES", "5") or "5"))
    ap.add_argument("--timeout", type=int, default=int(os.environ.get("DOWNLOAD_TIMEOUT", "120") or "120"))
    args = ap.parse_args()

    if not args.url.startswith(("http://", "https://")):
        raise SystemExit(f"无效的下载链接: {args.url}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / f".download-{os.getpid()}.part"

    print(f"开始下载: {args.url}", flush=True)
    info, size = download_and_verify(args.url, tmp, retries=max(1, args.retries), timeout=max(10, args.timeout))

    if size > 2 * 1024 * 1024 * 1024:
        tmp.unlink(missing_ok=True)
        raise SystemExit("文件超过 GitHub Release 单资产 2GB 上限，无法上传")

    asset = sanitize_custom_name(args.name) if args.name.strip() else gs.asset_file_name(info)
    final = out_dir / asset
    tmp.replace(final)

    summary = {
        "asset": asset,
        "path": final.as_posix(),
        "size": size,
        "bundleIdentifier": info["bundleIdentifier"],
        "name": info["name"],
        "version": info["version"],
        "buildVersion": info["buildVersion"],
    }
    print("下载完成: " + json.dumps(summary, ensure_ascii=False), flush=True)

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            for k in ("asset", "path", "size", "bundleIdentifier", "version", "buildVersion"):
                v = str(summary[k]).replace("\n", " ")
                fh.write(f"{k}={v}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
