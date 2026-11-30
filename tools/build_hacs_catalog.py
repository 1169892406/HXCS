#!/usr/bin/env python3
"""把 hacs/default 仓库清单 + HACS 官方元数据编译成 HXCS 插件内置目录。

用法（在 HXCS/ 下）：
    python3 tools/build_hacs_catalog.py

输入（tools/hacs-source/ 内，均可重新下载）：
  integration.json / plugin.json
      hacs/default 的仓库清单，JSON 数组，元素 "owner/repo"。
  meta-integration.json / meta-plugin.json
      https://data-v2.hacs.xyz/{integration,plugin}/data.json
      —— HACS 官方元数据 CDN，按 GitHub repo id 索引，含
         manifest_name（真实名称）、last_version（最新版本）、description、
         stargazers_count、downloads、last_updated、domain。

输出：src/runtime/hacs_catalog.json

## 为什么必须带版本（2026-12-01 用户「版本信息丢失了」）

第一版只用了 hacs/default 的 "owner/repo" 清单 —— 那份清单**只有仓库名**，
于是界面上一片 `v—`。版本/名称/简介都在 HACS 官方元数据里，本来就有，
是没接上。

## 为什么不在安装时才查版本

浏览列表要显示版本，若逐仓库打 GitHub API，6113 个 = 6113 次请求（还会限流）。
HACS 官方也是定期把元数据聚合成一份 CDN 快照给前端用。我们照它的做法：
**编译期打进包里**，运行时零网络。

## 体积与压缩

用"列式"压缩：字段名只出现一次，行是定长数组。6113 行的全量字段
（名称/版本/简介/星数/下载/更新日期/仓库）约 2.6MB —— .hpkg 是 zip，
压缩后约占几百 KB，可接受；换来打开列表即可显示版本，不再一片 `v—`。
"""
from __future__ import annotations

import json
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "tools" / "hacs-source"
OUT = ROOT / "src" / "runtime" / "hacs_catalog.json"

# 行内字段顺序（列式），改这里必须同步改 worker 的 _hacs_rows()
COLUMNS = ["repo", "domain", "name", "version", "desc", "stars", "downloads", "updated"]


def load_json(path: pathlib.Path):
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def build_index(meta: dict | None) -> dict[str, dict]:
    """把元数据索引成 full_name(小写) -> 条目，方便按 hacs/default 的 owner/repo 查。"""
    out: dict[str, dict] = {}
    if not meta:
        return out
    for _id, v in meta.items():
        fn = str(v.get("full_name") or "").strip()
        if not fn:
            continue
        out[fn.lower()] = v
    return out


def rows_for(repos: list[str], meta_idx: dict[str, dict]) -> list[list]:
    seen: set[str] = set()
    rows: list[list] = []
    for repo in repos:
        repo = str(repo or "").strip()
        if "/" not in repo:
            continue
        key = repo.lower()
        if key in seen:
            continue
        seen.add(key)
        m = meta_idx.get(key) or {}
        domain = str(m.get("domain") or "").strip().lower()
        if not domain:
            # 元数据缺失时退回仓库名（仅展示用；安装时以 zip 内 manifest 为准）
            domain = "".join(c if (c.isalnum() or c == "_") else "_"
                             for c in repo.rsplit("/", 1)[-1].lower()) or "integration"
        name = str(m.get("manifest_name") or "").strip() or domain
        # HACS 元数据的 last_version 有的带 v 前缀（v1.5.2）、有的不带（0.6.3）。
        # 统一去掉前导 v/V，界面再自己加 "v" —— 否则出现 "vv1.5.2"。
        version = str(m.get("last_version") or "").strip().lstrip("vV")
        desc = str(m.get("description") or "").strip()
        # 简介截断：列表只显示两行，全文没展示位；截 160 字符控制体积
        if len(desc) > 160:
            desc = desc[:159].rstrip() + "…"
        stars = int(m.get("stargazers_count") or 0)
        downloads = int(m.get("downloads") or 0)
        updated = str(m.get("last_updated") or "")[:10]
        rows.append([repo, domain, name, version, desc, stars, downloads, updated])
    rows.sort(key=lambda r: r[1])
    return rows


def main() -> None:
    integ = load_json(SRC / "integration.json") or []
    plug = load_json(SRC / "plugin.json") or []
    mi = build_index(load_json(SRC / "meta-integration.json"))
    mp = build_index(load_json(SRC / "meta-plugin.json"))
    print(f"元数据索引：integration={len(mi)} plugin={len(mp)}")

    ir = rows_for(integ, mi)
    pr = rows_for(plug, mp)

    with_ver_i = sum(1 for r in ir if r[3])
    with_ver_p = sum(1 for r in pr if r[3])
    doc = {
        "schema": 2,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": "https://github.com/hacs/default + https://data-v2.hacs.xyz",
        "columns": COLUMNS,
        "integrations": ir,
        "plugins": pr,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size = OUT.stat().st_size
    print(f"写入 {OUT}")
    print(f"  integrations={len(ir)}（带版本 {with_ver_i}，"
          f"{with_ver_i*100//max(1,len(ir))}%）")
    print(f"  plugins={len(pr)}（带版本 {with_ver_p}，"
          f"{with_ver_p*100//max(1,len(pr))}%）")
    print(f"  bytes={size} ({size/1024/1024:.2f} MB)")


if __name__ == "__main__":
    main()
