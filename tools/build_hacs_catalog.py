#!/usr/bin/env python3
"""把 hacs/default 仓库清单编译成 HXCS 插件内置的紧凑目录。

用法（在 HXCS/ 下）：
    python3 tools/build_hacs_catalog.py

输入：tools/hacs-source/integration.json、tools/hacs-source/plugin.json
     （都是 JSON 数组，元素形如 "owner/repo"，来自 hacs/default 仓库）
输出：src/runtime/hacs_catalog.json

## 为什么要内置而不是运行时去拉

1) 插件 iframe 与 worker 都不该为「打开列表」这一下做几千次网络请求；
   hacs/default 只有仓库名，真正的 domain / manifest 在各自仓库里，
   HACS 官方也是**安装时**才去解析 release。
2) 内置 = 离线可用、毫秒级、完全不受代理/限流影响。
3) 安装时再按 source_repo 解析最新 release 的 <domain>.zip，
   用现有 _latest_release + 资产挑选逻辑即可。

## 为什么用数组而不是对象

6113 + 1365 条如果每条都带 "repo"/"domain"/"type" 键，JSON 会涨到 ~700KB；
用 [repo, domain] 两个元素的数组，体积压到 ~300KB（.hpkg 里再压缩更小）。
"""
from __future__ import annotations

import json
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "tools" / "hacs-source"
OUT = ROOT / "src" / "runtime" / "hacs_catalog.json"


def norm_domain(repo: str) -> str:
    """由 owner/repo 推一个默认 domain（repo 名小写）。

    仅作**展示与去重**用；真实 domain 以安装时解压出的 manifest.json 为准
    （op_integration_install 会优先用 zip 根目录/清单里的 domain）。
    """
    name = repo.rsplit("/", 1)[-1].strip().lower()
    # HA domain 只允许小写字母数字下划线
    out = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in name)
    return out or "integration"


def load_list(path: pathlib.Path) -> list[str]:
    if not path.is_file():
        raise SystemExit(f"缺少源文件：{path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise SystemExit(f"{path} 不是数组")
    return [str(x).strip() for x in data if str(x).strip()]


def main() -> None:
    integrations = load_list(SRC / "integration.json")
    plugins = load_list(SRC / "plugin.json")

    def pack(items: list[str]) -> list[list[str]]:
        seen: set[str] = set()
        rows: list[list[str]] = []
        for repo in items:
            if "/" not in repo:
                continue
            key = repo.lower()
            if key in seen:
                continue
            seen.add(key)
            rows.append([repo, norm_domain(repo)])
        rows.sort(key=lambda r: r[1])
        return rows

    doc = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": "https://github.com/hacs/default",
        # 每条 [owner/repo, domain]
        "integrations": pack(integrations),
        "plugins": pack(plugins),
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size = OUT.stat().st_size
    print(f"写入 {OUT}")
    print(f"  integrations={len(doc['integrations'])} plugins={len(doc['plugins'])} "
          f"bytes={size} ({size/1024:.1f} KB)")


if __name__ == "__main__":
    main()
