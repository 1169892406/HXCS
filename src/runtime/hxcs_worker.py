#!/usr/bin/env python3
"""HXCS 合并版 Worker：社区商店 + HA 兼容运行时。

替代原 HXCS（WASM/Go）+ HX-Ha_Bridge（Python）两个插件，
合并为一个 Python 运行时插件。

工具清单：
  catalog_list       → 拉取社区注册表（GitHub）
  catalog_fetch      → 下载指定插件的 .hpkg 字节
  community_status   → 查询社区开关状态
  integration_load   → 加载 HA 风格集成包（映射到 op=load）
  config_flow        → 执行配置流程步骤
  entry_setup        → 启动 config entry
  entry_reload       → 重载 entry
  entry_remove       → 删除 entry
  service_call       → 调用集成内注册的服务

stdin/stdout JSON lines 是宿主控制面，与 HX-Ha_Bridge 同一协议。
"""
from __future__ import annotations

# ## vendored 依赖放成 zip 而不是目录（2026-11-01 实测约束）
#
# 插件的 .hpkg 有**包内文件数上限**（256）。把 aiohttp/pycryptodome/
# midealan 展开成目录是 588 个文件，直接超限打包失败。
# 打成单个 vendor.zip 后包内只算 1 个文件；Python 的 zipimport
# 原生支持从 zip 里 import 纯 Python 与 .so（3.12 起 .so 也支持）。
import os, sys


# ## 解压失败不得致命（2026-11-07 1.68 实测 PLUGIN_HEALTH_CHECK_FAILED 根因）
#
# 本函数在**模块导入期**执行 —— worker 进程的第一步。原实现在解压失败时直接
# 抛 OSError（只读盘 / 权限 / hxcs-vendor 残留），后果是：
#   · worker 进程启动即死，平台只看到 stdout EOF，健康检查零原因失败；
#   · 而商店核心功能（catalog_list / catalog_fetch / community_status / RPC
#     读写配置）**全部是标准库**，根本不依赖 vendor —— vendor 只服务 HA 集成
#     的第三方依赖（aiohttp/pycryptodome/midealan）。
# 所以正确语义是**尽力而为**：解压成功 → sys.path 加上（HA 集成可用）；
# 失败 → 打一条 stderr 警告，integration_load 时再因 ImportError 给出明确
# 报错，而不是把整个商店打死在启动第一步。
def _bootstrap_vendor() -> None:
    """把 vendored 依赖解压到持久化目录并加进 sys.path。

    # ## 为什么必须解压而不是直接从 zip import（2026-11-01 实测）

    优化前的做法是把依赖打成一个 vendor.zip（为了绕过 .hpkg 的
    256 文件上限）。但 **zipimport 不支持原生扩展**：
    pycryptodome 的 Crypto.Util._cpuid_c.cpython-312-x86_64-linux-gnu.so
    从 zip 里加载直接报 "Cannot load native module"。
    midealan 用 AES 加密设备通信，没有它集成完全不可用。

    所以：zip 打在包里（只占 1 个文件名额），首次启动**解压**到
    持久化目录（data/plugins/fs/<家庭>/hxcs.vendor/），之后所有代际
    直接复用（跨版本保留，不会每次升级都解压一遍）。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    zip_path = os.path.join(here, "vendor.zip")
    if not os.path.isfile(zip_path):
        return
    # ## 解压目标必须跨版本保留
    #
    # here = <data>/plugins/versions/<plugin_id>/<version>/runtime
    # → here.parents[3] = <data>/plugins，持久化区放 <data>/plugins/
    # 这样热升级重建物化目录后仍能复用已解压的依赖（不用每次重解压 6.5MB）。
    try:
        from pathlib import Path
        plugins_root = Path(here).parents[3]
        target = str(plugins_root / "hxcs-vendor")
    except (IndexError, OSError):
        target = os.path.join(here, "vendor-unpacked")
    marker = os.path.join(target, ".ok")
    if not os.path.isfile(marker):
        import zipfile, tempfile, shutil
        # ## 临时目录必须与目标同一文件系统（2026-11-01 实测）
        #
        # 原来用 tempfile.mkdtemp() 落在 /tmp（tmpfs），
        # os.replace 到 /opt（磁盘）直接报 Invalid cross-device link。
        # 改成在**目标父目录**建临时目录，最后 rename 过去（同设备，原子）。
        parent = os.path.dirname(target) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".hxcs-vendor-tmp-", dir=parent)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(tmp)
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            os.replace(tmp, target)
            tmp = None
            with open(marker, "w") as fh:
                fh.write("ok")
        finally:
            if tmp and os.path.isdir(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
    if target not in sys.path:
        sys.path.insert(0, target)


try:
    _bootstrap_vendor()
except Exception as _vendor_err:  # noqa: BLE001 —— 任何解压失败都不许打死进程
    # 商店核心全标准库；vendor 只服务 HA 集成。失败要可见（stderr，平台
    # 2026-11-07 起会把 worker stderr 末尾附进健康检查错误），但绝不能让
    # prepare/health 因为它挂掉 —— 否则整个插件"无法开启"，零原因。
    print(f"[hxcs] vendor 解压失败（HA 集成暂不可用，商店功能不受影响）: {_vendor_err}",
          file=sys.stderr, flush=True)

import asyncio
import time
import base64
import hashlib
import json
import os
import sys
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Any

from hx_ha_runtime.runtime import IntegrationRuntime


# ## 强制 IPv4 解析（2026-11-01 踩坑，2026-11-08 改为模块级一次安装）
#
# raw.githubusercontent.com 的 DNS 返回 IPv6 优先，而本机 IPv6 出网不通：
# python 默认走 IPv6 → TLS 握手超时（实测 25.6s），强制 IPv4 后 0.2s。
# curl 能通是因为它 Happy Eyeballs 自动回落 IPv4。
#
# **为什么放在模块级而不是每次请求 patch**：2026-11-08 实测发现，
# "代理失败→回退直连"路径上反复替换 socket.getaddrinfo 会留下状态，
# 导致回退后的直连反而 read timeout（12s）——那比不修还慢。
# 改为导入时安装一次，全程稳定生效。
#
# 边界：走 HTTP 代理时，getaddrinfo 解析的是**代理主机**（通常是 IP，不受影响）；
# 目标域名由代理自己解析，这部分无法在本进程控制——这正是"代理坏掉就该回退
# 直连"的意义所在（见 _http_get 的降级逻辑）。
def _install_ipv4_only() -> None:
    import socket as _socket
    if getattr(_socket.getaddrinfo, "_homex_v4_only", False):
        return
    _orig = _socket.getaddrinfo

    def v4_only(host, port, family=0, *a, **kw):
        return [x for x in _orig(host, port, family, *a, **kw)
                if x[0] == _socket.AF_INET]

    v4_only._homex_v4_only = True  # type: ignore[attr-defined]
    _socket.getaddrinfo = v4_only


_install_ipv4_only()


# —— config_flow 结果序列化 ——————————————————————————————————————

def _selector_of(marker) -> dict[str, Any]:
    """从 voluptuous 的标记对象里捞出字段元信息。

    voluptuous 把每个字段包成 vol.Required(...)/vol.Optional(...)，
    value 位置可能是：
      · 裸字符串 → 普通文本框
      · vol.In({...}) / vol.In([...]) → 下拉选项 + 默认值
      · 某个 Selector 实例（HA selector）→ 按 selector 类型判断控件
    这个函数只做"翻译"，不做校验 —— 校验仍由 voluptuous 在提交时做。
    """
    info: dict[str, Any] = {}
    # ## voluptuous 各标记对象的真实字段名（实测）
    #
    #   vol.In({...})  → .container  （不是 .schema！）
    #   vol.Required   → .default / .schema 包着内层
    #   Selector       → .config
    # 先把 Required/Optional 这层剥掉，再按内层对象的类型取候选值。
    inner = marker
    if hasattr(inner, "schema") and not isinstance(inner, (dict, list, str)):
        # vol.Required(x, default=y)：schema 是 x，default 在外层
        if getattr(inner, "default", None) is not None and not callable(inner.default):
            info["default"] = inner.default
        inner = inner.schema
    elif getattr(marker, "default", None) is not None and not callable(marker.default):
        info["default"] = marker.default

    container = getattr(inner, "container", None)
    val = container if container is not None else getattr(inner, "schema", inner)
    if isinstance(val, dict):
        info["options"] = [{"value": str(k), "label": str(v) if v != k else str(k)}
                           for k, v in val.items()]
        info["type"] = "select"
    elif isinstance(val, (list, tuple, set)):
        info["options"] = [{"value": str(x), "label": str(x)} for x in val]
        info["type"] = "select"
    elif hasattr(val, "as_selector"):
        # HA 的 selector
        cfg = getattr(val, "config", None)
        if cfg is not None and hasattr(cfg, "type"):
            info["type"] = "password" if cfg.type == "password" else "text"
        elif hasattr(cfg, "options"):
            info["options"] = [
                {"value": str(o.value if hasattr(o, "value") else o),
                 "label": str(o.label if hasattr(o, "label") else o)}
                for o in cfg.options
            ]
            info["type"] = "select"
        else:
            info["type"] = "text"
    return info


def _json_fallback(o: Any) -> str:
    """`json.dumps` 的兜底：把不可序列化对象写成带类型名的标记。

    与 `_is_undefined` 配合形成两道防线：已知哨兵在业务层就被过滤成"缺失"，
    其余未知对象在序列化层降级成 `<TypeName>`，而不是让 worker 崩掉。
    用尖括号标记，肉眼能直接看出"这里原本不是字符串"。
    """
    try:
        return f"<{type(o).__name__}>"
    except Exception:
        return "<unserializable>"


def _is_undefined(v: Any) -> bool:
    """判断是否为 HA / voluptuous 的 `Undefined` 单例。

    # 为什么必须单独判（2026-11-23，用户截图「Midea AC LAN 配置流程」）

    HA 的 `vol.UNDEFINED`（`homeassistant.util.UNDEFINED` 同源）是一个
    **既不是 None、也不是基本类型**的哨兵对象，语义是"这个键没有值"。
    它的 typing 里 `UndefinedType` 是单例，所以：

      · `if result.get("data") is not None:` —— **挡不住它**，会被当成有值；
      · 一旦进到 `json.dumps(response)` 就抛
        `TypeError: Object of type Undefined is not JSON serializable`；
      · 而抛点在 `main()` 的写响应那一行，异常逃出循环 ⇒ **worker 进程直接
        退出**，宿主只看到 stdout EOF，用户界面就一句
        「EOF (worker stderr 末尾:Traceback…)」。

    用类型名判断而不是 `import`：HXCS 不应为了一个哨兵去依赖 HA 的模块路径，
    而 voluptuous 与 homeassistant 两处的 Undefined 类名都是 `Undefined`。
    """
    if v is None:
        return False
    try:
        return type(v).__name__ == "Undefined"
    except Exception:
        return False


def _strip_undefined(obj: Any, _depth: int = 0) -> Any:
    """递归去掉结构里的 `Undefined` 哨兵（dict 里删键、list 里删元素）。

    为什么不是"逐个字段判"：config_flow 的返回值里 `data` / `errors` /
    `description_placeholders` / 每个 field 的 `default` 都可能是 Undefined，
    逐处加 `is not None and not _is_undefined(...)` 既啰嗦又容易漏
    （这次就是只判了 `is not None` 而漏了 Undefined）。在一处做递归净化，
    新增字段也自动覆盖。

    深度上限 8：config_flow 的返回结构不会有更深的嵌套，超过就当普通值处理，
    避免异常结构把这里拖成死循环。
    """
    if _depth > 8:
        return obj
    if _is_undefined(obj):
        return None
    if isinstance(obj, dict):
        return {k: _strip_undefined(v, _depth + 1) for k, v in obj.items()
                if not _is_undefined(v)}
    if isinstance(obj, (list, tuple)):
        return [_strip_undefined(v, _depth + 1) for v in obj if not _is_undefined(v)]
    return obj


def _flow_result_to_json(result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, tuple[tuple[Any, ...], Any]]]:
    """把 run_config_flow 的返回值拍平成前端可读的 JSON。

    返回 (前端 JSON, 字段类型线索)。后者用于下一轮把字符串还原成原始类型，
    详见 HxcsWorker.__init__ 里 _field_types 的注释。
    """
    out: dict[str, Any] = {"type": result.get("type", "unknown")}
    # coerce: field -> (原始候选值元组, 原始默认值)。空元组 = 没有候选约束。
    coerce: dict[str, tuple[tuple[Any, ...], Any]] = {}
    if result.get("step_id"):
        out["step_id"] = result["step_id"]
    if result.get("errors"):
        out["errors"] = result["errors"]
    if result.get("reason"):
        out["reason"] = result["reason"]
    if result.get("title"):
        out["title"] = result["title"]
    if result.get("entry_id"):
        out["entry_id"] = result["entry_id"]
    if result.get("description_placeholders"):
        out["description_placeholders"] = result["description_placeholders"]
    # `is not None` 挡不住 Undefined（见 _is_undefined 注释），必须两个都判。
    if result.get("data") is not None and not _is_undefined(result["data"]):
        out["data"] = result["data"]

    schema = result.get("data_schema")
    if schema is not None:
        fields = []
        raw = getattr(schema, "schema", schema)
        if isinstance(raw, dict):
            for key, marker in raw.items():
                # ## voluptuous 的 key 也可能是标记对象（2026-11-01 实测）
                #
                # 写法是 `{vol.Required("action", default="discovery"): vol.In({...})}`
                # —— Required 包在 **key** 上，不在 value 上。所以：
                #   · 真实字段名 = key.schema（不是 str(key)，那会印成 "Required(...)"）
                #   · required / default 都在 key 上
                #   · 候选值在 value（vol.In）的 .container 上
                real_key = key
                required = False
                default = None
                if hasattr(key, "schema") and not isinstance(key, (str, dict, list)):
                    # str(key) 会调用 voluptuous 的 __str__，正确输出字段名
                    real_key = str(key)
                    required = bool(getattr(key, "required", False))
                    d = getattr(key, "default", None)
                    if d is not None:
                        # default 可能是值，也可能是 defau< lamb达（vol 的
                        # default_factory 会包一层 lambda）；两种都取到真值
                        if callable(d):
                            try:
                                d = d()
                            except Exception:
                                d = None
                        if d is not None and not callable(d) and not _is_undefined(d):
                            default = d
                field = {"key": str(real_key), **_selector_of(marker)}
                # 记录**原始**候选项（_selector_of 把 value 都 str 化了，
                # 那是给前端看的形态；还原类型要用原值）。
                try:
                    raw_opts, raw_default = _raw_constraints(marker)
                    if raw_opts or raw_default is not None:
                        coerce[str(real_key)] = (raw_opts, raw_default)
                except Exception:
                    pass
                if default is not None:
                    field["default"] = default
                field["required"] = required
                fields.append(field)
        out["fields"] = fields
    # 收尾净化：见 _strip_undefined 的注释（data/errors/default 都可能藏 Undefined）
    return _strip_undefined(out), coerce


# 注册表地址（2026-11-21）。
#
# 默认指向**独立仓库** HXCS-Registry：发插件版本只需写那个仓库，
# 不会被 HXCS 源码仓库的发布节奏拖住。
DEFAULT_REGISTRY_URL = "https://raw.githubusercontent.com/1169892406/HXCS-Registry/main"

# 历史上的默认值（不是用户选择）：解析到它就自动升级到 DEFAULT_REGISTRY_URL。
LEGACY_REGISTRY_URLS = {
    "https://raw.githubusercontent.com/1169892406/HXCS/main",
    "https://raw.githubusercontent.com/1169892406/HXCS/master",
}


class HxcsWorker:
    def __init__(self) -> None:
        self.runtime: IntegrationRuntime | None = None
        # ## 上一轮 form 的字段类型线索（2026-11-09 修 midea KeyError）
        #
        # `domain -> {field_name: coerce_entry}`，coerce_entry 是
        # `(原始候选值集合, 原始默认值)`：用来把 JSON 回来的字符串**还原成
        # 集成期望的类型**。
        #
        # 为什么必须有：midea 的 async_step_auto 写的是
        #     device = self.devices[user_input[CONF_DEVICE]]
        # 而 self.devices 的 key 是 **int**（discover() 返回的设备 ID）。
        # HA 原生世界里 user_input 由 Python 直接构造，int 一路保持 int；
        # 但 HOMEX 走 JSON-RPC 往返，前端发回来必然是全字符串 ⇒
        # KeyError: 208907212949996（用户实测的 HXCS_ERROR）。
        #
        # 还原依据只用**插件自己给的**信息（vol.In 的候选项 / 默认值的类型），
        # 平台不猜业务语义。
        self._field_types: dict[str, dict[str, tuple[tuple[Any, ...], Any]]] = {}
        self.generation = 0
        self.draining = False
        self.config: dict[str, Any] = {}
        self.catalog_cache: dict[str, Any] | None = None
        # HACS 内置目录（2026-11-30）：首次访问时从包内 hacs_catalog.json 读一次，
        # 之后驻留内存。离线、毫秒级、不碰网络 —— 详情见 op_hacs_catalog 注释。
        self._hacs_cache: dict[str, Any] | None = None

    # —— 配置 ——————————————————————————————————————————————

    def _cfg(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    @property
    def community_enabled(self) -> bool:
        return bool(self._cfg("community_enabled", False))

    @property
    def ha_compat_enabled(self) -> bool:
        return bool(self._cfg("ha_compat_enabled", False))

    @property
    def registry_url(self) -> str:
        # ## 默认注册表已迁到独立仓库（2026-11-19）
        #
        # # 为什么拆库
        #
        # 原先 index.json 与 HXCS 源码同库。发一个插件版本要动源码仓库 ——
        # 注册表更新被源码的推送权限、发布节奏一起拖住，而这两件事本来就无关。
        # 拆开后：发插件 = 只写 HXCS-Registry；改 HXCS 源码 = 只写源码仓库。
        #
        # ## 已装实例的旧默认值要**自动跟随**（2026-11-21 用户报「注册地址错误」）
        #
        # manifest 的 schema 默认值只影响新装实例；已装实例把旧地址存进了安装配置，
        # 于是 1.0.22 的用户看到的仍是源码仓库地址（`.../HXCS/main`）—— 用户看到
        # 的就是"注册地址是错的"。而那个地址**不是用户的选择**，是我们当初写下的
        # 默认值，所以这里按"值等于旧默认"识别并升级到新地址（等价于迁移）。
        #
        # 只认**完全相等**的旧默认：用户自己填过的任何其它地址原样使用，不猜。
        current = str(self._cfg("registry_url", "") or "").strip().rstrip("/")
        if current in LEGACY_REGISTRY_URLS:
            return DEFAULT_REGISTRY_URL
        if current:
            return current
        return DEFAULT_REGISTRY_URL

    # —— HTTP 工具（Python 直连，不走宿主 session）—————————————————

    # ## 单次 HTTP 超时必须短于平台 RPC 超时（2026-11-08 1.68 实测根因）
    #
    # 平台 runtime_backend_python 的 rpcLocked 超时 = 30s，超时即
    # `p.cmd.Process.Kill()` —— **整个 worker 被杀**，随后所有工具（含
    # integrations_list ⇒ HA 集成卡、midea）全部不可用，用户看到"插件时好时坏"。
    #
    # 旧实现单次请求 45s > 30s ⇒ 代理不通时 worker 必然死在平台手里。
    # 现在单次 12s：worker 自己先超时、把错误作为**业务失败**返回，
    # 平台不杀进程，下一次调用照常可用。
    HTTP_TIMEOUT = 12.0
    # 星数刷新是**装饰性**数据，给更短的预算，绝不拖累主路径。
    STARS_TIMEOUT = 2.0

    def _http_get(self, url: str, max_bytes: int = 32 * 1024 * 1024,
                  extra_headers: dict[str, str] | None = None,
                  timeout: float | None = None) -> bytes:
        """GET 一个 URL；**代理失败自动回退直连**。

        ## 为什么必须回退（2026-11-08 1.68 实测）
        用户配置的代理（http://192.168.1.52:10808）失效时，旧实现仍只用代理
        ⇒ 全部请求超时 ⇒ 平台判 worker 卡死并杀掉。而同一台机器**直连 IPv4
        是通的**（curl -4 实测 2.9s，代理 50s 无响应）。
        代理的语义是"加速器"：它坏了应该降级到直连，而不是让功能整体不可用。
        因此：配了代理就先用代理，失败后自动用直连再试一次；两者都失败才报错，
        且错误信息里说明两次都失败（便于用户判断是网络还是代理）。

        返回值与旧实现一致（bytes）；失败抛异常。
        """
        to = timeout if timeout is not None else self.HTTP_TIMEOUT
        headers = {"Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)

        proxy = str(self._cfg("proxy_url", "")).strip()
        # ## 代理失效短期记忆（2026-11-08）
        #
        # 代理坏掉时每次请求都要白等 5s 再回退。记住"这个代理在 X 秒内不可用"，
        # 期间直接用直连；用户修好代理后最多等一个记忆窗口（5 分钟）自动恢复。
        # 只对**连接层失败**（超时/拒绝）记忆；HTTP 4xx/5xx 不记忆（那是目标侧问题）。
        now_ts = time.time()
        proxy_dead = bool(proxy) and now_ts < getattr(self, "_proxy_dead_until", 0.0) \
            and getattr(self, "_proxy_dead_addr", "") == proxy
        # ## GitHub 地址：镜像**优先**（2026-11-30 实测）
        #
        # raw.githubusercontent.com 直连抖动极大（5 次里 1 次 5.6s、4 次 30s 超时），
        # 而镜像稳定 1s 级。平台 RPC 硬上限 30s（超时杀 worker），直连先挂 20s
        # 就把预算烧光、连镜像的机会都没有 —— 所以顺序必须是镜像在前、直连在后
        # 且给短超时（个别网络只有直连能通，留个兜底）。
        mirror = self._mirror_of(url)
        attempts: list[tuple[str, str, str, float]] = []
        if mirror:
            attempts.append(("mirror", "", mirror, min(to, 12.0)))
        if proxy and not proxy_dead:
            attempts.append(("proxy", proxy, url, min(to, 10.0)))
        # GitHub 地址的直连只给 8s（给镜像留预算）；其它地址按原超时。
        attempts.append(("direct", "", url, min(to, 8.0) if mirror else to))
        if proxy and not proxy_dead:
            attempts.append(("proxy-retry", proxy, url, min(to, 10.0)))

        last_err: Exception | None = None
        for kind, px, cur_url, attempt_timeout in attempts:
            try:
                return self._http_get_once(cur_url, max_bytes, headers, px, attempt_timeout)
            except Exception as exc:  # noqa: BLE001 —— 网络层什么都可能抛
                last_err = exc
                if kind.startswith("proxy"):
                    # ★ 只有**快速失败**（连接被拒/DNS 失败）才记"代理不可用"。
                    # 超时不算：慢不等于坏，而慢的代理依然是这里唯一能出网的路。
                    msg = str(exc).lower()
                    fast_fail = ("refused" in msg) or ("resolve" in msg) or ("name or service" in msg)
                    if fast_fail:
                        self._proxy_dead_until = time.time() + 30.0
                        self._proxy_dead_addr = px
                continue
        if last_err is not None:
            raise last_err
        raise RuntimeError(f"请求失败：{url}")

    # 镜像前缀（顺序即优先级）。2026-11-30 实测（本机直连）：
    #   gh-proxy.com 1.0s / ghproxy.net 慢且偶发挂 / raw 直连抖动大。
    MIRROR_PREFIXES = ("https://gh-proxy.com/", "https://ghproxy.net/")

    @classmethod
    def _mirror_of(cls, url: str) -> str | None:
        """把 GitHub 直链换成镜像链；非 GitHub 地址返回 None（不该走镜像）。"""
        if not url.startswith("https://"):
            return None
        u = str(url)
        if not (u.startswith("https://raw.githubusercontent.com/")
                or u.startswith("https://github.com/")
                or u.startswith("https://objects.githubusercontent.com/")
                or u.startswith("https://release-assets.githubusercontent.com/")):
            return None
        if u.startswith(cls.MIRROR_PREFIXES[0]) or u.startswith(cls.MIRROR_PREFIXES[1]):
            return None
        return cls.MIRROR_PREFIXES[0] + u

    def _http_once(self, method: str, url: str, max_bytes: int, headers: dict[str, str],
                   proxy: str, timeout: float, body: bytes | None = None,
                   ok_statuses: tuple[int, ...] = (200,)) -> bytes:
        """单次尝试（指定代理或直连）。

        IPv4 强制在**模块级**安装一次（见文件顶部 _install_ipv4_only），
        这里不再每次 patch/restore getaddrinfo —— 反复替换全局解析器会在
        "代理失败→回退直连"这条路径上留下半开 socket 与解析器状态，
        实测导致回退后的直连反而 read timeout（2026-11-08 1.68 实测）。
        """
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        opener = urllib.request.build_opener(*handlers)  # 空 handlers = 直连
        return self._read_resp(opener, req, timeout, max_bytes, url, ok_statuses)

    def _http_get_once(self, url: str, max_bytes: int, headers: dict[str, str],
                       proxy: str, timeout: float) -> bytes:
        return self._http_once("GET", url, max_bytes, headers, proxy, timeout)

    @staticmethod
    def _read_resp(opener, req, timeout: float, max_bytes: int, url: str,
                   ok_statuses: tuple[int, ...] = (200,)) -> bytes:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status not in ok_statuses:
                raise RuntimeError(f"HTTP {resp.status}: {url}")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise RuntimeError(f"响应超过 {max_bytes} 字节")
            return data

    def _http_request(self, method: str, url: str, body: bytes | None = None,
                      headers: dict[str, str] | None = None,
                      max_bytes: int = 1 << 20, timeout: float | None = None,
                      ok_statuses: tuple[int, ...] = (200,)) -> bytes:
        """带代理回退的通用请求（GET/POST/PUT 共用一套 attempts）。

        与 `_http_get` 同一套降级策略（代理 → 直连 → 代理重试），只是多了
        方法/请求体/可接受状态码 —— GitHub Contents API 的写入是 PUT，
        返回 201 而不是 200，不能沿用"必须 200"的旧判据。
        """
        to = timeout if timeout is not None else self.HTTP_TIMEOUT
        hdrs = {"Accept": "application/vnd.github+json" if "api.github.com" in url else "*/*"}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)

        proxy = str(self._cfg("proxy_url", "")).strip()
        now_ts = time.time()
        proxy_dead = bool(proxy) and now_ts < getattr(self, "_proxy_dead_until", 0.0) \
            and getattr(self, "_proxy_dead_addr", "") == proxy
        attempts: list[tuple[str, str]] = []
        if proxy and not proxy_dead:
            attempts.append(("proxy", proxy))
        attempts.append(("direct", ""))
        if proxy and not proxy_dead:
            attempts.append(("proxy-retry", proxy))

        last_err: Exception | None = None
        for kind, px in attempts:
            try:
                attempt_timeout = min(to, 10.0) if kind.startswith("proxy") else to
                return self._http_once(method, url, max_bytes, hdrs, px, attempt_timeout,
                                       body=body, ok_statuses=ok_statuses)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if kind.startswith("proxy"):
                    msg = str(exc).lower()
                    if ("refused" in msg) or ("resolve" in msg) or ("name or service" in msg):
                        self._proxy_dead_until = time.time() + 30.0
                        self._proxy_dead_addr = px
                    continue
                raise
        if last_err is not None:
            raise last_err
        raise RuntimeError(f"请求失败：{url}")

    # —— 社区商店工具 ————————————————————————————————————————

    def op_catalog_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        """拉取注册表 index.json，返回插件清单。"""
        if not self.community_enabled:
            raise RuntimeError("社区插件未启用：请在 HXCS 配置页打开「启用社区插件」")
        url = self.registry_url.rstrip("/") + "/index.json"
        # 20s：索引只有几 KB，但代理链路建立慢时 12s 会误杀（2026-11-21 实测）。
        body = self._http_get(url, max_bytes=1 << 20, timeout=20.0)
        idx = json.loads(body)

        # ## 星数：只读缓存，**绝不在这次请求里刷新**（2026-11-19 修）
        #
        # # 原来错在哪（用户「代理配置了也不通」「你确定你推送了吗」两轮实测）
        #
        # `_refresh_github_stars()` 在 **catalog_list 的同步路径上**调用：
        #   ① 它先 `_registry_repos()` 再拉一次 index.json；
        #   ② 然后 4 个仓库**串行**打 api.github.com，每仓 3s、总预算 6s。
        # 服务器实测这一步 **10.04 秒**（2026-11-19 12:2x 用 worker 自己的
        # `_http_get` 复现：单次 index 0.41s，星数刷新 10.04s）。
        # 拉索引 0.4s + 星数 10s 已逼近平台 RPC 30s 上限，一旦代理慢一点
        # 就整只 worker 被 `p.cmd.Process.Kill()` 杀掉 ⇒ 用户看到
        # 「注册表不可达（直连慢或被阻断）」，而**同一秒 curl 直连是 200**。
        #
        # 现在：这里只**读**已有缓存（内存或磁盘），过期就先用注册表原值返回，
        # 由下面的后台刷新去补。星数是装饰性数据，不该决定商店能不能打开。
        #
        # 缓存为空时也不等：先返回原值，下一次进来时缓存已经有了。
        live = getattr(self, "_gh_stars", {}) or {}
        if not live:
            cached = self._stars_cache_load()
            if cached:
                live = cached
        if live:
            for p in idx.get("plugins", []):
                pid = p.get("plugin_id")
                if pid in live:
                    p["github_stars"] = live[pid]
        # 过期与否只影响"要不要起后台刷新"，不影响这次响应。
        if self._stars_stale():
            self._stars_refresh_async()

        # 把 repos 映射喂给后台刷新（1.0.22）：旧行为里 _refresh_github_stars
        # 会自己再拉一次 index.json —— 无预算上限的那一次 fetch 正是 29.6s
        # 抖动的主力。现在直接复用刚解析好的 idx，0 次额外网络。
        self._repos_cache = {
            p["plugin_id"]: p["source_repo"]
            for p in idx.get("plugins", []) if p.get("source_repo")
        }
        # ha_compat 关闭时过滤 HA 集成包
        if not self.ha_compat_enabled:
            idx["plugins"] = [p for p in idx.get("plugins", []) if p.get("type") != "ha_integration"]
        return idx

    def op_test_connection(self, payload: dict[str, Any]) -> dict[str, Any]:
        """探测注册表可达性（平台的「测试连通」按钮调这个）。

        # 契约（与平台 probe.go 的 TestConnectionView 对齐）

        返回 `{ok, target, latency_ms, provider, failure?}`：
          · ok=True  ⇒ 注册表 index.json 拉得到且能解析；
          · ok=False ⇒ failure.kind 给**可分类**的结论（unreachable / timeout /
                        invalid_response），message 给人看。

        # 为什么分类在这里做（不在平台）

        只有插件同时看得见：用户配的代理、直连回退、HTTP 状态码、解析错误。
        平台拿到的只是最终结果，在那一层再猜一遍等于造第二套判据
        （平台 probe.go 的注释也是这个口径）。

        # 为什么不复用 catalog_list

        那个会顺带刷新 GitHub 星数（最多 6s 预算）。诊断要的是"现在通不通"，
        把它拖成 6 秒会让用户以为测试卡死。这里只做一次最小请求。
        """
        if not self.community_enabled:
            return {
                "ok": False,
                "target": self.registry_url,
                "latency_ms": 0,
                "failure": {"kind": "disabled",
                            "message": "社区插件未启用：请先打开「启用社区插件」"},
            }
        url = self.registry_url.rstrip("/") + "/index.json"
        started = time.time()
        try:
            body = self._http_get(url, max_bytes=1 << 20)
        except Exception as exc:
            elapsed = int((time.time() - started) * 1000)
            msg = str(exc)
            # 分类：超时 vs 不可达 vs 其它。这三类的处置完全不同
            # （等一会儿 / 检查网络或代理 / 看响应内容），混成一个"失败"没法指导。
            low = msg.lower()
            if "timeout" in low or "timed out" in low:
                kind = "timeout"
            elif "unreachable" in low or "refused" in low or "resolve" in low or "ssl" in low or "connect" in low:
                kind = "unreachable"
            else:
                kind = "failed"
            return {
                "ok": False,
                "target": url,
                "latency_ms": elapsed,
                "failure": {"kind": kind, "message": msg[:300]},
            }
        elapsed = int((time.time() - started) * 1000)
        try:
            idx = json.loads(body)
            plugins = idx.get("plugins")
            if not isinstance(plugins, list):
                raise ValueError("index.json 缺少 plugins 数组")
        except Exception as exc:
            return {
                "ok": False,
                "target": url,
                "latency_ms": elapsed,
                "failure": {"kind": "invalid_response",
                            "message": f"注册表返回无法解析：{str(exc)[:200]}"},
            }
        trust = idx.get("trust_root") or {}
        return {
            "ok": True,
            "target": url,
            "latency_ms": elapsed,
            "provider": "github-raw",
            "sample": {
                "plugins": len(plugins),
                "registry_version": idx.get("registry_version", ""),
                "trust_key_id": trust.get("key_id", ""),
            },
        }

    # —— 注册表自动维护（2026-11-21 用户「增加一个自动检测插件仓库版本，自动更新注册表功能」）——

    def _gh_headers(self) -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        tok = str(self._cfg("github_token", "")).strip()
        if tok:
            h["Authorization"] = "Bearer " + tok
        return h

    def _gh_json(self, url: str, method: str = "GET", payload: dict[str, Any] | None = None,
                 timeout: float = 20.0, ok: tuple[int, ...] = (200,)) -> Any:
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        raw = self._http_request(method, url, body=body, headers=self._gh_headers(),
                                 max_bytes=8 << 20, timeout=timeout, ok_statuses=ok)
        if not raw:
            return None
        return json.loads(raw)

    @staticmethod
    def _ver_parts(v: str) -> tuple[list[int], list[str]]:
        """拆成（数字核心, 预发布段）：`2.0.0-alpha.180` → ([2,0,0], [alpha,180])。"""
        raw = str(v or "").strip().lstrip("vV")
        core, _, pre = raw.partition("-")
        nums: list[int] = []
        for seg in core.split("."):
            nums.append(int(seg) if seg.isdigit() else 0)
        pres = [x for x in pre.split(".") if x] if pre else []
        return nums, pres

    @classmethod
    def _ver_gt(cls, a: str, b: str) -> bool:
        """a 是否比 b 新（语义化比较，正确处理预发布与 `alpha.9` vs `alpha.47`）。"""
        na, pa = cls._ver_parts(a)
        nb, pb = cls._ver_parts(b)
        n = max(len(na), len(nb))
        for i in range(n):
            x = na[i] if i < len(na) else 0
            y = nb[i] if i < len(nb) else 0
            if x != y:
                return x > y
        # 核心相同：有预发布 < 无预发布（2.0.0-alpha < 2.0.0）
        if pa and not pb:
            return False
        if pb and not pa:
            return True
        for i in range(max(len(pa), len(pb))):
            x = pa[i] if i < len(pa) else ""
            y = pb[i] if i < len(pb) else ""
            if x == y:
                continue
            if x.isdigit() and y.isdigit():
                return int(x) > int(y)
            if x.isdigit() != y.isdigit():
                return y.isdigit()  # 数字段比字母段新（alpha.1 > alpha）
            return x > y
        return False

    def _registry_doc(self) -> dict[str, Any]:
        body = self._http_get(self.registry_url.rstrip("/") + "/index.json",
                              max_bytes=4 << 20, timeout=20.0)
        return json.loads(body)

    def _latest_release(self, source_repo: str) -> dict[str, Any] | None:
        """取仓库里**版本号最大**的 release（含 prerelease，跳过 draft）。

        ⚠ 不能用 `/releases/latest`：本生态的发布**全是 prerelease**
        （HX-MI 的 alpha.17x 每条都是 prerelease=true），latest 会返回 404，
        于是"检测不到新版本"看起来像功能坏了。这里列 20 条自己挑最大的。
        """
        owner_repo = str(source_repo or "").replace("https://github.com/", "").rstrip("/")
        if "/" not in owner_repo:
            return None
        rels = self._gh_json(
            f"https://api.github.com/repos/{owner_repo}/releases?per_page=20", timeout=20.0)
        best = None
        for rel in rels or []:
            if rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "").lstrip("vV")
            if not tag:
                continue
            if best is None or self._ver_gt(tag, str(best.get("tag_name") or "").lstrip("vV")):
                best = rel
        if best is None:
            return None
        return {
            "version": str(best.get("tag_name") or "").lstrip("vV"),
            "tag": best.get("tag_name"),
            "assets": [
                {"name": a.get("name"), "url": a.get("browser_download_url"),
                 "size": a.get("size")}
                for a in best.get("assets") or []
            ],
        }

    @staticmethod
    def _norm_name(x: str) -> str:
        """把 `homex.xiaomi_miot` 与 `homex_xiaomi_miot`、`homex-xiaomi-miot` 归一。"""
        out = []
        for ch in str(x or "").lower():
            if ch.isalnum():
                out.append(ch)
        return "".join(out)

    @classmethod
    def _pick_asset(cls, plugin_id: str, version: str,
                    assets: list[dict[str, Any]]) -> dict[str, Any] | None:
        """从 release 资产里挑出这版插件的 .hpkg。

        ## 命名不是唯一形态（2026-11-21 实测踩到）
        发布脚本产出的资产名是 `homex.xiaomi_miot-2.0.0-alpha.180.hpkg`（**带点**），
        而插件 id 也带点、有的仓库又写成下划线。只认一种写法会直接判"没有资产"，
        于是功能看起来没生效。这里把两边都归一化成纯字母数字再比，并要求文件名
        里出现**这一版的版本号**（防止挑到同仓库另一个插件的包）。
        """
        want_pid = cls._norm_name(plugin_id)
        want_ver = cls._norm_name(version)
        cands = []
        for a in assets or []:
            nm = str(a.get("name") or "")
            if not nm.lower().endswith(".hpkg"):
                continue
            nn = cls._norm_name(nm)
            if want_pid and want_pid not in nn:
                continue
            if want_ver and want_ver not in nn:
                continue
            cands.append(a)
        return cands[0] if cands else None

    def op_registry_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """只读检测：注册表里的版本 vs 各插件仓库里的最新 release。

        返回逐项 {plugin_id, current, latest, outdated, asset}；**不改任何东西**。
        这是"自动检测"的安全半边 —— 没有 token 也能用。
        """
        if not self.community_enabled:
            raise RuntimeError("社区插件未启用：请先打开「启用社区插件」")
        idx = self._registry_doc()
        rows: list[dict[str, Any]] = []
        outdated = 0
        for p in idx.get("plugins", []):
            pid = p.get("plugin_id") or ""
            cur = str(p.get("version") or "")
            repo = p.get("source_repo") or ""
            row: dict[str, Any] = {"plugin_id": pid, "name": p.get("name") or pid,
                                   "current": cur, "latest": "", "outdated": False,
                                   "asset": "", "asset_size": 0, "note": ""}
            if not repo:
                row["note"] = "注册表条目没有 source_repo（HA 集成或手工收录）"
                rows.append(row)
                continue
            try:
                rel = self._latest_release(repo)
            except Exception as exc:  # noqa: BLE001
                row["note"] = "查询仓库失败：" + str(exc)[:120]
                rows.append(row)
                continue
            if not rel:
                row["note"] = "仓库没有可用的 release"
                rows.append(row)
                continue
            row["latest"] = rel["version"]
            if self._ver_gt(rel["version"], cur):
                row["outdated"] = True
                outdated += 1
                hit = self._pick_asset(pid, rel["version"], rel["assets"])
                if hit is not None:
                    row["asset"] = str(hit.get("name") or "")
                    row["asset_size"] = int(hit.get("size") or 0)
                    row["asset_url"] = hit.get("url")
                else:
                    row["note"] = "release 里没有匹配的 .hpkg 资产"
            rows.append(row)
        return {"ok": True, "registry_url": self.registry_url, "updated_at": idx.get("updated_at"),
                "checked": len(rows), "outdated": outdated, "plugins": rows,
                "dry_run": bool(self._cfg("registry_sync_dry_run", True)),
                "has_token": bool(str(self._cfg("github_token", "")).strip())}

    def op_registry_policy(self, payload: dict[str, Any]) -> dict[str, Any]:
        """回报自动维护的当前配置（界面显示用，不做任何网络请求）。"""
        state = {}
        p = self._integrations_dir()
        if p is not None:
            f = p.parent / "registry-sync-state.json"
            if f.is_file():
                try:
                    state = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    state = {}
        return {
            "auto": bool(self._cfg("auto_registry_sync", False)),
            "interval_hours": int(self._cfg("registry_sync_interval_hours", 6) or 6),
            "dry_run": bool(self._cfg("registry_sync_dry_run", True)),
            "registry_repo": str(self._cfg("registry_repo", "1169892406/HXCS-Registry")),
            "has_token": bool(str(self._cfg("github_token", "")).strip()),
            "last": state,
        }

    def _registry_put(self, repo: str, path: str, data: bytes, message: str) -> dict[str, Any]:
        """把文件写进注册表仓库（Contents API；已存在则带 sha 覆盖）。"""
        import base64 as _b64
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        sha = ""
        try:
            cur = self._gh_json(url, timeout=20.0)
            sha = str((cur or {}).get("sha") or "")
        except Exception:
            sha = ""
        payload: dict[str, Any] = {
            "message": message,
            "content": _b64.b64encode(data).decode("ascii"),
        }
        if sha:
            payload["sha"] = sha
        return self._gh_json(url, method="PUT", payload=payload, timeout=60.0,
                             ok=(200, 201))

    def op_registry_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """把「仓库有更新」的插件写进注册表（可选 dry-run）。

        做的事（逐项，任何一项失败不影响其它项）：
          ① 下载 release 里的 .hpkg；
          ② 校验它是 zip（.hpkg 就是 zip，防止把 HTML 错误页当包）；
          ③ PUT 到注册表 `plugins/<同目录>/releases/<资产名>`；
          ④ 全部下载完再**一次**提交 index.json（版本/URL/sha 三个字段）。

        ## 为什么默认 dry-run
        这是**对外可见的写操作**（别人打开商店就能看到）。默认只报告"会做什么"，
        用户显式关掉「仅检测不推送」才真的推。写操作永远需要 token。
        """
        if not self.community_enabled:
            raise RuntimeError("社区插件未启用：请先打开「启用社区插件」")
        token = str(self._cfg("github_token", "")).strip()
        dry = bool(self._cfg("registry_sync_dry_run", True))
        repo = str(self._cfg("registry_repo", "1169892406/HXCS-Registry")).strip()
        if not dry and not token:
            raise RuntimeError("推送需要 GitHub Token（配置页「GitHub Token」，需对该仓库有写权限）")

        idx = self._registry_doc()
        plugins = idx.get("plugins", [])
        applied: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        changed = False

        for p in plugins:
            pid = p.get("plugin_id") or ""
            cur = str(p.get("version") or "")
            src = p.get("source_repo") or ""
            if not src:
                continue
            try:
                rel = self._latest_release(src)
            except Exception as exc:  # noqa: BLE001
                failed.append({"plugin_id": pid, "error": "查仓库失败：" + str(exc)[:120]})
                continue
            if not rel or not self._ver_gt(rel["version"], cur):
                continue
            asset = self._pick_asset(pid, rel["version"], rel["assets"])
            if asset is None:
                failed.append({"plugin_id": pid,
                               "error": f"release {rel['version']} 里没有匹配的 .hpkg 资产"})
                continue
            new_url_and_sha = {
                "plugin_id": pid, "from": cur, "to": rel["version"], "asset": asset["name"],
            }
            if dry:
                new_url_and_sha["dry_run"] = True
                applied.append(new_url_and_sha)
                continue
            try:
                body = self._http_request("GET", asset["url"], max_bytes=64 << 20,
                                          headers={"Accept": "application/octet-stream"},
                                          timeout=120.0, ok_statuses=(200, 302))
                if len(body) < 1024 or body[:2] != b"PK":
                    raise RuntimeError(f"下载内容不像 .hpkg（{len(body)} 字节，非 zip）")
                sha = hashlib.sha256(body).hexdigest()
                # 目录沿用该条目现有 package_url 的所在目录（不同插件的约定可能不同）
                old_url = str(p.get("package_url") or "")
                dir_part = old_url.rsplit("/", 1)[0] if "/" in old_url else f"plugins/{pid}/releases"
                new_rel = f"{dir_part}/{asset['name']}"
                self._registry_put(repo, new_rel, body,
                                   f"registry: {pid} {rel['version']}")
                p["version"] = rel["version"]
                p["package_url"] = new_rel
                p["package_sha256"] = sha
                changed = True
                new_url_and_sha.update({"package_url": new_rel, "sha256": sha})
                applied.append(new_url_and_sha)
            except Exception as exc:  # noqa: BLE001
                failed.append({"plugin_id": pid, "error": str(exc)[:160]})

        if changed and not dry:
            idx["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            data = json.dumps(idx, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            self._registry_put(repo, "index.json", data, "registry: 同步插件版本")

        out = {"ok": True, "dry_run": dry, "registry_repo": repo,
               "applied": applied, "failed": failed, "changed": changed,
               "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        # 落一份状态，供界面与后台任务显示"上次做了什么"
        try:
            d = self._integrations_dir()
            if d is not None:
                f = d.parent / "registry-sync-state.json"
                f.write_text(json.dumps(
                    {"at": out["at"], "dry_run": dry, "applied": applied,
                     "failed": failed, "changed": changed}, ensure_ascii=False),
                    encoding="utf-8")
        except Exception:
            pass
        return out

    def op_catalog_fetch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """下载指定插件的 .hpkg 字节（base64 + sha256）。"""
        if not self.community_enabled:
            raise RuntimeError("社区插件未启用")
        package_url = str(payload.get("package_url", ""))
        if not package_url or "://" in package_url or package_url.startswith("/"):
            raise RuntimeError("package_url 必须是注册表内相对路径")
        url = self.registry_url.rstrip("/") + "/" + package_url
        # ## 安装包下载要给足时间（2026-11-21 用户「从社区注册表下载安装包失败：PLUGIN_TIMEOUT」）
        #
        # 默认 HTTP_TIMEOUT=12s 对**索引**够用（几十 KB），但 .hpkg 是 5~7 MB：
        # 走代理实测 4~7s，赶上代理忙或直连抖动就顶穿 12s；再叠加"代理失败→回退
        # 直连"的那次重试，单次 RPC 直接撞平台 30s 上限 ⇒ 用户看到 PLUGIN_TIMEOUT。
        #
        # 这里给包下载单独放宽到 25s，并且**只试一次**（下载失败就该如实报错，
        # 让用户看到"下载失败"而不是等到被平台杀掉）。manifest 的
        # execution_timeout_ms 也同步提到 60s（平台上限），给底座留余量。
        body = self._http_get(url, max_bytes=32 << 20, timeout=25.0)
        got = hashlib.sha256(body).hexdigest()
        expected = str(payload.get("expect_sha256", "")).lower()
        if expected and got != expected:
            raise RuntimeError(f"包摘要不匹配：期望 {expected[:16]}… 实际 {got[:16]}…")
        return {
            "package_b64": base64.b64encode(body).decode("ascii"),
            "sha256": got,
            "size": len(body),
        }

    def op_community_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        """查询社区开关状态。"""
        return {
            "enabled": self.community_enabled,
            "registry": self.registry_url,
            "registry_v": "1",
            "ha_compat": self.ha_compat_enabled,
            "proxy_url": str(self._cfg("proxy_url", "")),
        }

    # —— HA 集成管理 ——————————————————————————————————————

    def op_integrations_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        """列出可加载的集成 + 已加载的集成。

        # ## 扫描持久化目录而不是物化目录（2026-11-01 修复）

        物化目录（prepare 的 root）每次热升级都会从包重建，手动放进
        <version>/integrations/ 的集成在下一次升级就"消失"。改为扫描
        持久化层 data/plugins/fs/<namespace>/<plugin_id>/integrations/——
        这个目录跨版本保留。物化目录里的 integrations 也扫（兼容旧数据）。
        """
        result = {"available": [], "loaded": [], "ha_compat": self.ha_compat_enabled}
        seen = set()
        # 候选目录：持久化目录 + 物化目录（后者兼容手工放置）
        #
        # ## 路径推导修正（2026-11-01 平台实测）
        #
        # prepare 的 root 字段传的是 stateRoot（runtime/<pid>/<hh>），不是
        # 物化目录；之前用 parents[2] 推导全错，导致平台调用时 available
        # 恒为空。真正的物化目录是进程 cwd（resolver 的 g.Path），
        # 形如 <data>/plugins/versions/<pid>/<ver> → cwd.parents[2] = plugins。
        candidates = []
        ns = getattr(self, "namespace", "")
        cwd = Path.cwd()
        try:
            data_plugins = cwd.parents[2]
        except IndexError:
            data_plugins = None
        if ns and data_plugins and (data_plugins / "fs").is_dir():
            candidates.append(data_plugins / "fs" / ns / "homex.hxcs" / "integrations")
        # 物化目录本身（手工放置兼容）+ stateRoot（历史版本曾放这里）
        rroot = getattr(self, "runtime_root", "")
        if rroot:
            candidates.append(Path(rroot) / "integrations")
        for integ_dir in candidates:
            if not integ_dir.is_dir():
                continue
            for d in sorted(integ_dir.iterdir()):
                if not (d.is_dir() and (d / "manifest.json").exists()):
                    continue
                mf = json.loads((d / "manifest.json").read_text())
                domain = mf.get("domain", d.name)
                if domain in seen:
                    continue
                seen.add(domain)
                result["available"].append({
                    "domain": domain,
                    "name": mf.get("name", d.name),
                    "version": mf.get("version", ""),
                    "description": mf.get("description", ""),
                    "config_flow": mf.get("config_flow", False),
                    "path": str(d),
                })
        # ## 星数与注册表请求都不在这里做（2026-11-08 1.68 实测：29.6s → 贴死 30s 超时）
        #
        # 旧实现在这里做了两件**非必要**的重活：
        #   ① _refresh_github_stars()：最多 6s 预算，串行打 GitHub API
        #   ② 再拉一次 index.json：坏代理时 6s+
        # 两者叠加让 integrations_list 达到 29.6s，而平台 RPC 超时是 30s ——
        # 一旦超时 worker 被杀，用户看到的是"HA 集成/midea 时有时无"。
        #
        # HA 集成卡片的星数本来就没有展示价值（它们不是本仓库的插件），
        # 注册表里也没有它们的 github_stars。所以这里直接给 0，把这条
        # 路径做成纯本地扫描（毫秒级）。
        for item in result["available"]:
            item["github_stars"] = 0

        # 已加载的：优先看 entries（已 setup 的 config entry）；
        # 没有 entry 的看 runtime.installed（install 后已注册但还没配设备的）
        if self.runtime:
            for entry_id, entry in getattr(self.runtime, "entries", {}).items():
                result["loaded"].append({
                    "domain": entry.domain,
                    "entry_id": entry_id,
                    "state": entry.state.value if hasattr(entry.state, "value") else str(entry.state),
                })
            # runtime.integrations 是 install() 后已注册的包字典
            for domain in getattr(self.runtime, "integrations", {}).keys():
                if not any(l["domain"] == domain for l in result["loaded"]):
                    result["loaded"].append({"domain": domain, "entry_id": "", "state": "installed"})
        return result

    def _hacs_doc(self) -> dict[str, Any]:
        """读包内内置的 HACS 目录（只读一次，之后驻留内存）。

        ## 为什么内置而不是现拉（2026-11-30 用户：「读取商店插件列表注册到
        ## HXCS 兼容 HA 插件列表中来」）

        hacs/default 仓库只有 `owner/repo` 字符串清单，真正的 domain/manifest
        在各个仓库里 —— HACS 官方也是**安装时**才解析 release。所以：
          · 浏览：内置这份清单（6113 集成 + 1365 前端卡片），离线毫秒级；
          · 安装：才按 source_repo 打一次 GitHub API 取最新 release 的 <domain>.zip。
        这样「打开列表」永远不碰网络，也不受代理/限流影响；
        代价只是清单随插件版本更新（重新生成 hacs_catalog.json 再发包）。

        ## schema 2 起字段变多（2026-12-01 用户「版本信息丢失了」）
        第一版只有 [repo, domain]，界面上一片 `v—`。现在并入 HACS 官方元数据
        （data-v2.hacs.xyz）的 名称/版本/简介/星数/下载/更新日期，行是定长数组，
        字段名在 doc["columns"] 里只出现一次（列式，省体积）。
        schema 1 的旧文档也能读（行短就按缺失处理）。
        """
        if self._hacs_cache is not None:
            return self._hacs_cache
        here = Path(__file__).resolve().parent
        path = here / "hacs_catalog.json"
        if not path.is_file():
            raise RuntimeError("内置 HACS 目录缺失（包内 hacs_catalog.json 不存在）")
        self._hacs_cache = json.loads(path.read_text(encoding="utf-8"))
        return self._hacs_cache

    def op_catalog_browse(self, payload: dict[str, Any]) -> dict[str, Any]:
        """HACS 商店浏览：对内置目录做**服务端**搜索/分页。

        ## 为什么要服务端分页（别在前端切）
        6113+1365 条全量返回会被平台插件的响应信封拦住（插件→宿主回包有字节
        上限），且 iframe 一次渲染几千行会卡死。所以只返回当前页（默认 50），
        搜索/翻页都在这里做 —— UI 只负责显示一页。

        ## 参数（都可缺省）
          kind:   "integration"（默认）| "plugin"
          query:  子串匹配 owner/repo 或 domain（不区分大小写）
          page:   1 起，默认 1
          page_size: 默认 50，上限 200
        返回 {kind, total, page, page_size, has_more,
              items:[{repo, domain, name, version, desc, stars, downloads, updated, type}]}
        """
        doc = self._hacs_doc()
        kind = str(payload.get("kind") or "integration").strip().lower()
        if kind not in ("integration", "plugin"):
            kind = "integration"
        rows = doc.get("integrations" if kind == "integration" else "plugins") or []
        q = str(payload.get("query") or "").strip().lower()
        if q:
            # 搜索覆盖 repo / domain / 名称（用户在列表里看到的三个字段都要能搜）
            rows = [r for r in rows
                    if q in str(r[0]).lower()
                    or q in str(r[1]).lower()
                    or (len(r) > 2 and q in str(r[2]).lower())]
        try:
            page = int(payload.get("page") or 1)
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = int(payload.get("page_size") or 50)
        except (TypeError, ValueError):
            page_size = 50
        page = max(1, page)
        page_size = max(1, min(200, page_size))
        total = len(rows)
        start = (page - 1) * page_size
        chunk = rows[start:start + page_size]
        typ = "ha_integration" if kind == "integration" else "ha_plugin"
        items = [self._hacs_row(r, typ) for r in chunk]
        return {
            "kind": kind,
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": start + len(chunk) < total,
            "items": items,
        }

    @staticmethod
    def _hacs_row(r: list, typ: str) -> dict[str, Any]:
        """把列式一行展开成对象；缺失列按空值处理（兼容 schema 1 的短行）。"""
        def at(i: int, default: Any = "") -> Any:
            return r[i] if len(r) > i and r[i] is not None else default
        return {
            "repo": at(0),
            "domain": at(1),
            "name": at(2) or at(1),
            "version": at(3),
            "desc": at(4),
            "stars": at(5, 0),
            "downloads": at(6, 0),
            "updated": at(7),
            "type": typ,
        }

    def op_catalog_install(self, payload: dict[str, Any]) -> dict[str, Any]:
        """安装一条 HACS 目录条目：按 source_repo 解析最新 release 的 <domain>.zip，
        下载后复用 op_integration_install 的落地+自动加载逻辑。

        ## 为什么单独一条 op 而不是让前端拼 package_url
        HACS 的资产名是 `<domain>.zip`（不带版本号），且版本要先查 GitHub API
        才知道 —— 这是唯一必须联网的一步，放这里（安装本就是长操作）而不放
        浏览路径。复用 `_latest_release`（列 20 条挑最大，兼容全 prerelease）。

        参数：repo（owner/repo，必填）| domain（可选，缺省用目录推的）
        返回：{domain, version, tag, asset, bytes, loaded, load_error}
        """
        repo = str(payload.get("repo") or "").strip()
        if "/" not in repo:
            raise RuntimeError("缺少 repository（形如 owner/repo）")
        rel = self._latest_release(repo)
        if not rel:
            raise RuntimeError(f"{repo} 没有可用的 release")
        domain_hint = str(payload.get("domain") or repo.rsplit("/", 1)[-1]).strip()
        asset = self._pick_hacs_zip(domain_hint, rel.get("assets") or [])
        if not asset:
            raise RuntimeError(f"{repo} 最新 release {rel.get('tag')} 里没有 <domain>.zip 资产")
        body = self._download_release_asset(asset["url"])
        inner = self._install_zip_bytes(body, domain_hint)
        return {
            "domain": inner.get("domain") or domain_hint,
            "version": rel.get("version"),
            "tag": rel.get("tag"),
            "asset": asset.get("name"),
            "bytes": inner.get("bytes"),
            "loaded": inner.get("loaded"),
            "load_error": inner.get("load_error"),
        }

    # 旧工具名别名（2026-12-01 工具契约通用化）：平台侧不应出现品牌名，
    # 新名见 manifest.provides.tools 的 catalog_browse / catalog_install。
    def op_hacs_catalog(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.op_catalog_browse(payload)

    def op_hacs_install(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.op_catalog_install(payload)

    def _download_release_asset(self, url: str) -> bytes:
        """下载 GitHub release 资产，**带镜像回退**（2026-11-30 实测）。

        ## 为什么必须镜像
        直连 `github.com/.../releases/download/...` 会 302 到
        `release-assets.githubusercontent.com`（Azure Blob），本机到那台
        的 TLS 握手直接超时（实测 handshake operation timed out）。
        而 **API 域名 api.github.com 直连是通的**（1.9s）—— 所以解析元数据
        不用镜像，只有**下二进制**这一步要走镜像。

        实测（服务器直连）：gh-proxy.com 7.2s / ghproxy.net 91s / 直连超时。
        平台 RPC 硬上限 30s（超时杀 worker），所以**镜像优先**：
        直连放最后且只给 6s，否则一次白等 20s 就把预算烧光（实测 30s 超时）。

        注：`_http_get` 自 2026-11-30 起对 GitHub 地址已内置"镜像优先"策略，
        这里保留显式列表是为了让下载超时更宽松（默认 12s 对 64MB 包偏紧）。
        """
        last: Exception | None = None
        if url.startswith("https://github.com/"):
            # 镜像优先（直连已知不可用，别先烧 20s 预算）
            attempts = [
                ("https://gh-proxy.com/" + url, 22.0),
                ("https://ghproxy.net/" + url, 22.0),
                (url, 6.0),  # 个别网络直连能通，兜底给短超时
            ]
        else:
            attempts = [(url, 20.0)]
        for u, to in attempts:
            try:
                return self._http_get(u, max_bytes=64 << 20, timeout=to)
            except Exception as exc:  # noqa: BLE001
                last = exc
                continue
        raise RuntimeError(f"下载 release 资产失败（含镜像回退）：{last}")

    @classmethod
    def _pick_hacs_zip(cls, domain: str, assets: list[dict[str, Any]]) -> dict[str, Any] | None:
        """从 HACS release 资产里挑 `<domain>.zip`（大小写/分隔符归一）。

        ## 为什么不复用 _pick_asset
        `_pick_asset` 是给平台 .hpkg 用的：要求 `.hpkg` 后缀且文件名里带**版本号**。
        HACS 的集成包是 `<domain>.zip`，**不带**版本号（版本在 tag 上），条件完全不同。

        HACS 常见形态：
          · 单集成：`<domain>.zip`（推荐形态，根下就是集成目录）
          · 整个仓库：`<repo>.zip`（根下是一个目录树，install 时有兜底识别）
        优先精确 `<domain>.zip`，其次任意单一 .zip，最后放弃。
        """
        want = cls._norm_name(domain)
        zips = [a for a in assets or [] if str(a.get("name") or "").lower().endswith(".zip")]
        if not zips:
            return None
        for a in zips:
            stem = str(a.get("name") or "")[:-4]
            if cls._norm_name(stem) == want:
                return a
        for a in zips:
            stem = str(a.get("name") or "")[:-4]
            if want and want in cls._norm_name(stem):
                return a
        # 兜底：只有一个 zip 就用它（很多 HACS 集成直接发整仓 zip）
        return zips[0] if len(zips) == 1 else None

    def op_integration_install(self, payload: dict[str, Any]) -> dict[str, Any]:
        """下载 HA 集成 zip 并解压到持久化 integrations 目录。

        # ## 为什么不走浏览器 + installFromPackage（2026-11-01 实测）

        两个硬障碍：
          ① HA 集成是 zip，而 installFromPackage 只接 .hpkg；
          ② 浏览器 crypto.subtle 只在 HTTPS/localhost 可用，
             http 访问时 undefined（用户报 "Cannot read properties of undefined (reading 'digest')"）。

        改由 worker 自己下载（走 proxy_url 代理，平台侧 Python 直连），
        校验 sha256 后解压到 data/plugins/fs/<家庭>/homex.hxcs/integrations/。
        """
        if not self.ha_compat_enabled:
            raise RuntimeError("HA 兼容未启用：请在 HXCS 配置页打开「兼容 HA 插件」")
        registry = self._cfg("registry_url", "")
        package_url = str(payload.get("package_url", ""))
        if not package_url:
            raise RuntimeError("缺少 package_url")
        if package_url.startswith("http://") or package_url.startswith("https://"):
            url = package_url
        else:
            url = registry.rstrip("/") + "/" + package_url
        body = self._http_get(url, max_bytes=64 << 20)
        # sha256 校验（注册表声明的值）
        expect = str(payload.get("expect_sha256", "")).lower()
        if expect:
            got = hashlib.sha256(body).hexdigest()
            if got != expect:
                raise RuntimeError(f"包摘要不匹配：期望 {expect[:16]}… 实际 {got[:16]}…")
        return self._install_zip_bytes(body, str(payload.get("domain") or ""))

    def _install_zip_bytes(self, body: bytes, domain_hint: str = "") -> dict[str, Any]:
        """把已下载的集成 zip 字节解压落地并加载（install 与 hacs_install 共用）。"""
        # 解压到持久化目录
        integ_dir = self._integrations_dir()
        if integ_dir is None:
            raise RuntimeError("无法定位集成的持久化目录")
        integ_dir.mkdir(parents=True, exist_ok=True)
        import io, zipfile, tempfile, shutil
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            names = zf.namelist()
            # zip 根目录下的第一个目录名即集成 domain（HA 约定）
            roots = [n.split("/")[0] for n in names if "/" in n]
            domain = domain_hint or (roots[0] if roots else "integration")
            tmp = Path(tempfile.mkdtemp(prefix="hx-integ-", dir=str(integ_dir)))
            try:
                zf.extractall(tmp)
                src = tmp / domain
                if not src.is_dir():
                    # ★ 先判平铺（2026-11-30 实测 midea_ac_lan.zip）：HACS 单集成
                    # 最常见形态是 manifest.json 与各 .py 直接在**根下**。
                    # 必须先判这个 —— 平铺包里往往只有一个 `translations/`
                    # 子目录，若先走"唯一子目录"兜底就会把 translations 当成
                    # 集成目录，报「缺少 manifest.json」。
                    if (tmp / "manifest.json").is_file():
                        src = tmp
                    else:
                        subs = [d for d in tmp.iterdir() if d.is_dir()]
                        if len(subs) == 1:
                            src = subs[0]
                        else:
                            raise RuntimeError("zip 结构无法识别：根下应只有一个目录或 manifest.json")
                # 校验 manifest 存在
                if not (src / "manifest.json").is_file():
                    raise RuntimeError("集成包缺少 manifest.json")
                # HA 集成清单里的 domain 才是权威（平铺 zip 的 domain_hint
                # 可能只是仓库名）；能读出来就校正 dest 目录名。
                try:
                    _mf = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
                    if str(_mf.get("domain") or "").strip():
                        domain = str(_mf["domain"]).strip()
                except Exception:
                    pass
                dest = integ_dir / domain
                if dest.exists():
                    shutil.rmtree(dest)
                if src == tmp:
                    # 平铺形态：tmp 本身要整体搬走，不能 shutil.move(tmp, dest)
                    # 到自身子路径；用 copytree 后由 finally 清理 tmp。
                    shutil.copytree(str(tmp), str(dest))
                else:
                    shutil.move(str(src), str(dest))
                # ## 安装即加载（用户 2026-11-01 要求）
                #
                # "安装就应该直接进已安装列表，不需要单独点加载"。
                # 解压完立刻交给运行时注册，配置页的 HA 集成区块直接显示"已加载"，
                # 后续只差 config_flow 配设备。
                loaded = False
                load_error = ""
                if self.runtime is not None:
                    try:
                        self.runtime.install(Path(dest))
                        loaded = True
                    except Exception as e:  # noqa: BLE001
                        load_error = str(e)
                return {
                    "domain": domain, "path": str(dest), "bytes": len(body),
                    "loaded": loaded, "load_error": load_error,
                }
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def op_integration_remove(self, payload: dict[str, Any]) -> dict[str, Any]:
        """卸载 HA 集成：删除已配置的 entry + 从 runtime 摘除 + 删除本地目录。

        用户 2026-11-02：「安装后卡片没有和其他卡片一样显示没有卸载等」。
        社区插件安装后能在已安装列表里停用/卸载，HA 集成也必须有对应入口。
        """
        self._require_ha()
        self._accept_mutation()
        domain = str(payload.get("domain", ""))
        if not domain:
            raise RuntimeError("缺少 domain")
        # ## keep_files：停用 vs 卸载的分界（2026-11-02）
        #
        # 标准卡片的开关语义是"停用"（保留安装，只是不启动），
        # 菜单里的「卸载」才是"删掉"。两者不能共用同一个动作——
        # 否则用户点一下开关就把集成文件删了，装都装不回来。
        #   keep_files=true  → 停用：从 runtime 摘除，本地文件保留
        #   keep_files=false → 卸载：摘除 + 删文件
        keep_files = bool(payload.get("keep_files", False))

        removed_entries = []
        # ① 摘掉该 domain 的所有 config entries
        for entry_id in tuple(self.runtime.entries):
            entry = self.runtime.entries[entry_id]
            if getattr(entry, "domain", None) != domain:
                continue
            removed_entries.append(entry_id)
            self.runtime.entries.pop(entry_id, None)
        # ② 从 runtime.integrations 摘除（不重启 worker 也能立刻失效）
        self.runtime.integrations.pop(domain, None)
        # ③ 卸载才删本地目录；停用保留
        integ_dir = self._integrations_dir()
        target = integ_dir / domain if integ_dir is not None else None
        if not keep_files and target is not None and target.is_dir():
            import shutil
            shutil.rmtree(target, ignore_errors=True)
        path_deleted = bool(target and not target.exists())
        return {
            "domain": domain,
            "removed_entries": removed_entries,
            "path_deleted": path_deleted,
            "disabled_only": keep_files,
            # ## removed：给平台看的明确卸载回执（2026-12-03）
            #
            # 平台为代管对象留有一份持久登记（界面列表的数据源，插件不可用时也在）。
            # 那份登记**只增不删**：清单里没出现的对象不会被当成删除——因为"这次没扫到"
            # 不等于"用户卸载了"（详见平台 derived_api.go 的说明，那条保护不能破）。
            # 所以卸载这件事必须由这里**明确说出来**：
            #   · 停用（keep_files=true）⇒ False：对象还在，只是没加载；
            #   · 卸载且文件确实已删除 ⇒ True：平台据此删除对应的持久登记。
            # 只在文件真的删掉后才为真，避免"卸载失败却把登记清了"。
            "removed": (not keep_files) and path_deleted,
        }

    def _autoload_integrations(self) -> tuple[list[str], list[str]]:
        """把持久化目录里的集成全部 install 进 runtime。

        HA 的集成是"装了就该能用"——真实 HA 重启后 config entry 自动恢复，
        不需要用户再点一次加载。这里对齐这个语义。
        """
        if self.runtime is None:
            return [], []
        integ_dir = self._integrations_dir()
        if integ_dir is None or not integ_dir.is_dir():
            return [], []
        loaded: list[str] = []
        errors: list[str] = []
        for d in sorted(integ_dir.iterdir()):
            if not (d.is_dir() and (d / "manifest.json").exists()):
                continue
            try:
                pkg = self.runtime.install(d)
                loaded.append(pkg.domain)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{d.name}: {e}")
        return loaded, errors

    # ## GitHub 星数刷新（用户 2026-11-02 定稿）
    #
    # 用户明确：不用他的 token，按未认证的 60 次/小时限流来，缓存 60 分钟。
    #   · 每次使用 4~5 个 API 调用（每个仓库一次）
    #   · 60 分钟一次 → 5 次/小时，远低于 60 次限额
    #   · 缓存落盘，进程重启后仍然有效
    #   · 失败静默回落注册表静态值（不影响任何业务）
    GITHUB_STARS_TTL = 60 * 60  # 60 分钟

    STARS_TOTAL_BUDGET = 4.0

    # —— 星数：读缓存 / 判过期 / 后台刷新（2026-11-19）———————————————
    #
    # 这三个方法是为了把「刷新」从 catalog_list 的同步路径上摘下来。
    # 设计约束（都是踩出来的）：
    #   · 读缓存必须**不做网络请求**：一次都不做，否则等于没拆；
    #   · 后台刷新必须**不抛异常到调用方**：星数失败不能影响商店；
    #   · 不能起线程：worker 是单进程 RPC 循环，多线程会与请求处理抢
    #     stdout/stdin 管道（平台按行读写 JSON，实测会串包）。所以用
    #     "下次请求顺手刷新"的惰性策略 —— 见下方 _stars_tick()。

    def _stars_cache_load(self) -> dict[str, int]:
        """只读磁盘缓存（0 次网络）。读失败返回 {}。"""
        path = self._stars_cache_path()
        if path is None:
            return {}
        try:
            if not path.exists():
                return {}
            data = json.loads(path.read_text(encoding="utf-8"))
            stars = data.get("stars") or {}
            self._gh_stars = stars
            self._gh_stars_at = float(data.get("at", 0.0))
            return stars
        except Exception:
            return {}

    def _stars_stale(self) -> bool:
        """缓存是否该刷新了（纯时间判断，不做网络）。"""
        return time.time() - getattr(self, "_gh_stars_at", 0.0) >= self.GITHUB_STARS_TTL

    def _stars_refresh_async(self) -> None:
        """惰性刷新：记一笔"待刷新"，由下一个 RPC 的空闲点执行。

        ⚠ 不复用 threading：worker 与平台之间是**按行 JSON 管道**，
        多线程同时写 stdout 会串包（历史实测）。这里只置标志位。
        """
        self._gh_stars_pending = True

    def _stars_tick(self) -> None:
        """在 RPC 处理前调用：有 pending 才真的刷，且失败静默。

        这样 catalog_list 自己永远不等网络，而星数仍会在下一次交互时更新。
        """
        if not getattr(self, "_gh_stars_pending", False):
            return
        self._gh_stars_pending = False
        try:
            self._refresh_github_stars()
        except Exception:
            pass

    def _refresh_github_stars(self) -> None:
        """从 GitHub API 拉星数（无 token，60 分钟缓存）。

        设计约束（用户 2026-11-02）：
          · 绝不使用用户的 token（不入配置、不入请求头）
          · 未认证限流 60 次/小时；一次刷新 4~5 次调用，
            60 分钟一轮 = 5 次/小时，安全余量充足
          · 失败不改星数（保留注册表静态值），不阻塞业务
        """
        now = time.time()
        if now - getattr(self, "_gh_stars_at", 0.0) < self.GITHUB_STARS_TTL:
            return

        cache_path = self._stars_cache_path()
        # 磁盘缓存新鲜 → 直接用，不打 API
        if cache_path and cache_path.is_file():
            try:
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                if now - float(data.get("at", 0)) < self.GITHUB_STARS_TTL:
                    self._gh_stars = data.get("stars", {})
                    self._gh_stars_at = float(data.get("at", 0))
                    return
            except Exception:
                pass

        try:
            repos = self._registry_repos()
        except Exception:
            return
        fresh: dict[str, int] = {}
        # ## 总预算（2026-11-08）：星数是装饰性数据，绝不能拖累 catalog_list
        #
        # 旧实现 4~5 个仓库串行、每个可用 45s ⇒ 最坏 180s，而平台 RPC 超时
        # 30s 会把 worker 杀掉。现在每个 3s 超时 + 总预算 6s：预算耗尽就
        # 带着已拿到的部分返回，剩下的等下一轮（星数短暂不一致无害）。
        deadline = time.time() + self.STARS_TOTAL_BUDGET
        for plugin_id, repo in repos.items():
            if time.time() >= deadline:
                break
            owner_repo = repo.replace("https://github.com/", "").rstrip("/")
            if "/" not in owner_repo:
                continue
            try:
                body = self._http_get(
                    f"https://api.github.com/repos/{owner_repo}",
                    max_bytes=1 << 20,
                    timeout=self.STARS_TIMEOUT,
                )
                meta = json.loads(body)
                fresh[plugin_id] = int(meta.get("stargazers_count", 0))
            except Exception:
                continue
        if fresh:
            self._gh_stars = fresh
            self._gh_stars_at = now
            if cache_path:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(
                        json.dumps({"at": now, "stars": fresh}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception:
                    pass

    def _stars_cache_path(self) -> "Path | None":
        integ_dir = self._integrations_dir()
        if integ_dir is None:
            return None
        return integ_dir.parent / "github-stars.json"

    def _registry_repos(self) -> dict[str, str]:
        # 1.0.22：catalog_list 解析 idx 时会填 _repos_cache，后台刷新直接
        # 复用（0 次网络）。缓存缺失（worker 刚启动、还没人打开过商店）才
        # 回落网络拉取 —— 那条路径本就该少见：pending 只由 catalog_list 置位。
        cached = getattr(self, "_repos_cache", None)
        if cached:
            return cached
        url = self.registry_url.rstrip("/") + "/index.json"
        raw = self._http_get(url, max_bytes=1 << 20)
        reg = json.loads(raw)
        return {
            p["plugin_id"]: p["source_repo"]
            for p in reg.get("plugins", [])
            if p.get("source_repo")
        }

    def _integrations_dir(self) -> "Path | None":
        """持久化 integrations 目录（跨版本保留）。"""
        ns = getattr(self, "namespace", "")
        try:
            data_plugins = Path.cwd().parents[2]
        except IndexError:
            return None
        if not ns:
            return None
        return data_plugins / "fs" / ns / "homex.hxcs" / "integrations"

    # —— HA 运行时工具（从 HX-Ha_Bridge 移植）———————————————

    def op_load(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.ha_compat_enabled:
            raise RuntimeError("HA 兼容未启用：请在 HXCS 配置页打开「兼容 HA 插件」")
        self._accept_mutation()
        # ## path 可以缺省（2026-11-02）——停用后再启用只需要 domain
        #
        # 前端标准卡片的开关是"启用/停用"，启用时只知道 domain。
        # 这时从持久化目录找 <integrations>/<domain> 即可，不用前端拼路径。
        raw_path = payload.get("path")
        if not raw_path:
            domain = str(payload.get("domain", ""))
            if not domain:
                raise RuntimeError("缺少 path 或 domain")
            integ_dir = self._integrations_dir()
            if integ_dir is None or not (integ_dir / domain).is_dir():
                raise RuntimeError(f"集成 {domain} 不在本地（可能已卸载）")
            raw_path = str(integ_dir / domain)
        package = self.runtime.install(Path(raw_path))
        return {"domain": package.domain, "manifest": package.manifest}

    async def op_config_flow(self, payload: dict[str, Any]) -> dict[str, Any]:
        """执行 config_flow 的一步，把 HA 的返回值转成前端可渲染的 JSON。

        # ## 为什么要在 worker 里转（而不是返回原对象）

        HA 的 data_schema 是 voluptuous 的 Schema 对象，里面嵌着
        vol.Required / vol.In / selector 等标记对象 —— json.dumps 直接
        序列化会失败。前端只关心三件事：字段名、控件类型、可选项，
        所以在这里拍平成 [{key, required, type, options, default}]。
        """
        self._require_ha()
        self._accept_mutation()
        # ## input 必须能表达"还没提交"（2026-11-01 实测踩坑）
        #
        # midea 的 async_step_user 写的是 `if user_input is not None:`，
        # 传 {} 会被当成"用户提交了空表单"→ KeyError: 'action'。
        # 这里保证：没有 input 字段时传 None（而不是空 dict）。
        user_input = payload.get("input", None)
        if isinstance(user_input, dict) and not user_input:
            user_input = None
        # ## flow_handle：同一 domain 只保留一条进行中的流程（2026-11-09）
        #
        # midea 这类集成的 config_flow 把发现结果存在**实例**上（self.devices），
        # 下一步按 id 取。平台此前每次调用都新建实例 ⇒ 第二步必 KeyError
        # （用户实测：HXCS_ERROR: 208907212949996 —— 一个无说明的设备 ID）。
        #
        # 用 domain 当 handle 而不是随机 id：同一插件的配置流程天然是串行的
        # （用户在界面上一步步点），并发两条同 domain 流程没有真实场景，而
        # 随机 id 要求前端每轮都带同一个值 —— 前端漏带就退化回旧行为，
        # 等于修复随时可能失效。
        domain = str(payload.get("domain", ""))
        # ## 按上一轮 form 的类型线索还原（2026-11-09 修 midea KeyError）
        #
        # 前端开出的值是 JSON 字符串（HTML option value 只能是字符串），而集成
        # 可能用 int 作 dict key（midea 的 self.devices 就是）。这里按插件自己
        # 给出的候选项/默认值把类型还原回去 —— 依据只来自插件，平台不猜语义。
        user_input = _coerce_input(user_input, self._field_types.get(domain, {}))
        result = await self.runtime.run_config_flow(
            domain, user_input, payload.get("step", "user"), flow_handle=domain
        )
        out, coerce = _flow_result_to_json(result)
        # 记下这一轮的类型线索，供下一次调用还原（同一 domain 覆盖写：
        # 配置流程是串行的，旧轮次的线索对下一轮没有意义）。
        if coerce:
            self._field_types[domain] = coerce
        else:
            self._field_types.pop(domain, None)
        return out

    async def op_entry_setup(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_ha()
        self._accept_mutation()
        return {"ok": await self.runtime.async_setup(payload["entry_id"])}

    async def op_entry_reload(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_ha()
        self._accept_mutation()
        return {"ok": await self.runtime.async_reload(payload["entry_id"])}

    async def op_entry_remove(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_ha()
        self._accept_mutation()
        return {"ok": await self.runtime.async_remove(payload["entry_id"])}

    async def op_service_call(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_ha()
        self._accept_mutation()
        value = await self.runtime.hass.services.async_call(
            payload["domain"], payload["service"], payload.get("data"), blocking=True
        )
        return {"result": value}

    # —— 生命周期 ——————————————————————————————————————————

    def op_health(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {"state": "draining" if self.draining else "ready",
                "ha_runtime": self.runtime is not None,
                "community": self.community_enabled,
                "ha_compat": self.ha_compat_enabled}

    async def op_drain(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.draining = True
        # drain 不能崩—— hass 事件循环没起来时 async_block_till_done 会抛异常，
        # 抛了 → Worker 死 → 宿主写响应 broken pipe（用户实测：保存配置后测试连通报此错）。
        if self.runtime:
            try:
                await asyncio.wait_for(self.runtime.hass.async_block_till_done(), timeout=3.0)
            except Exception:
                pass  # 超时/异常都当作已 drain，让代际切换完成
        return {"state": "drained"}

    async def op_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.draining = True
        if self.runtime:
            try:
                for entry_id in tuple(self.runtime.entries):
                    if self.runtime.entries[entry_id].state.value == "loaded":
                        await asyncio.wait_for(self.runtime.async_unload(entry_id), timeout=3.0)
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.runtime.hass.async_block_till_done(), timeout=3.0)
            except Exception:
                pass
        return {"state": "stopped", "exit": True}

    # —— 内部 ——————————————————————————————————————————————

    def _require_ha(self) -> None:
        if self.runtime is None:
            raise RuntimeError("HA 运行时未初始化")
        if int(getattr(self, '_cur_gen', 0)) != self.generation:
            raise RuntimeError("HA_COMPAT_STALE_GENERATION")

    def _accept_mutation(self) -> None:
        if self.draining:
            raise RuntimeError("HA_COMPAT_DRAINING")

    # —— 分发 ——————————————————————————————————————————————

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        # 星数刷新已改为 main() 里的后台 asyncio 任务（见 star_ticker）：
        # dispatch 里绝不做任何网络刷新 —— 1.0.21 的惰性 tick 放在这里，
        # 冷缓存时实测仍把下一个 catalog_list 拖到 29.6s（贴着平台 30s 上限）。
        if op == "prepare":
            self.generation = int(request["generation"])
            root = Path(request["root"])
            self.runtime_root = str(root)
            self.namespace = str(request["namespace"])
            namespace = str(request["namespace"])
            # 读取配置（平台通过 prepare 传入）
            self.config = request.get("config", {})
            key_hex = os.environ.pop("HX_HA_MASTER_KEY", "")
            # 初始化 HA 运行时（如果需要）
            if len(key_hex) == 64:
                self.runtime = await IntegrationRuntime(root, namespace, bytes.fromhex(key_hex)).start()
            # ## 启动时自动加载已安装的集成（2026-11-01 修复）
            #
            # 事故：装过 Midea AC LAN（已解压到持久化目录），但重启后新
            # worker 的 runtime.integrations 是空的 —— install() 只在
            # integration_install 那一刻调用过。用户点「配置」时
            # run_config_flow 直接 KeyError: 'midea_ac_lan'。
            #
            # 修复：prepare 时扫持久化目录，把每个集成 install 进 runtime。
            # 单个集成加载失败不影响其它（记进 load_errors 供排查）。
            autoloaded, load_errors = self._autoload_integrations()
            return {"generation": self.generation, "state": "prepared",
                    "ha_runtime": self.runtime is not None,
                    "community": self.community_enabled,
                    "autoloaded": autoloaded,
                    "load_errors": load_errors}

        # 生成校验
        self._cur_gen = int(request.get("generation", 0))
        if self._cur_gen != self.generation:
            raise RuntimeError("HA_COMPAT_STALE_GENERATION")

        # 分发
        handler = getattr(self, f"op_{op}", None)
        if handler is None:
            raise RuntimeError(f"unsupported operation: {op}")

        result = handler(request)
        # 如果 result 是 coroutine（async 方法），await 它
        if asyncio.iscoroutine(result):
            result = await result
        return result


def _raw_constraints(marker: Any) -> tuple[tuple[Any, ...], Any]:
    """从 voluptuous 标记里取**原始**候选项与默认值（不做 str 化）。

    与 `_selector_of` 的分工：那个产出"给前端看的形态"（value 一律字符串，
    因为 HTML 的 option value 只能是字符串）；这个产出"还原类型用的原值"。

    返回 (候选项元组, 默认值)。没有候选约束时元组为空 —— 调用方据此决定是否
    需要还原（空元组 + 无默认值 ⇒ 不需要）。
    """
    inner = marker
    default: Any = None
    if hasattr(inner, "schema") and not isinstance(inner, (dict, list, str)):
        d = getattr(inner, "default", None)
        if d is not None and not callable(d):
            default = d
        inner = inner.schema
    else:
        d = getattr(marker, "default", None)
        if d is not None and not callable(d):
            default = d

    container = getattr(inner, "container", None)
    val = container if container is not None else getattr(inner, "schema", inner)
    if isinstance(val, dict):
        return tuple(val.keys()), default
    if isinstance(val, (list, tuple, set)):
        return tuple(val), default
    return (), default


def _coerce_input(user_input: Any, constraints: dict[str, tuple[tuple[Any, ...], Any]]) -> Any:
    """把 JSON 回来的 user_input 按上一轮 form 的类型线索还原。

    # 规则（只做**不改变语义**的还原）

      1. 候选值里有类型相同但"字符串形态相同"的原始值 ⇒ 用那个原始值
         （`"208907212949996"` → `208907212949996`）；
      2. 没有候选约束时，看默认值的类型：默认是 int/bool 就把字符串转过去；
      3. 都不命中 ⇒ **原样保留字符串**（宁可让集成自己报错，也不猜）。

    # 为什么不做全量类型推断

    集成期望什么类型只有它自己知道。平台能拿到的证据只有"它自己给出的候选值
    和默认值"，用这两样还原是**有依据**的；再多猜一步就会把
    `"0755"` 这样的字符串电话/编号转成 int 而丢前导零 —— 那类破坏比原错误更难查。
    """
    if not isinstance(user_input, dict) or not constraints:
        return user_input
    out = dict(user_input)
    for key, (raw_opts, raw_default) in constraints.items():
        if key not in out:
            continue
        v = out[key]
        if not isinstance(v, str):
            continue
        # ① 候选值里找"字符串形态相同"的原始值
        matched = False
        for opt in raw_opts:
            if not isinstance(opt, bool) and str(opt) == v:
                out[key] = opt
                matched = True
                break
        if matched:
            continue
        # ② 用默认值的类型
        if isinstance(raw_default, bool):
            if v.lower() in ("true", "1", "yes", "on"):
                out[key] = True
            elif v.lower() in ("false", "0", "no", "off"):
                out[key] = False
        elif isinstance(raw_default, int) and not isinstance(raw_default, bool):
            try:
                out[key] = int(v)
            except ValueError:
                pass
        elif isinstance(raw_default, float):
            try:
                out[key] = float(v)
            except ValueError:
                pass
    return out


async def registry_ticker(worker: "HxcsWorker") -> None:
    """注册表自动维护（2026-11-21）。

    ## 为什么放在后台线程而不是定时任务里直接跑

    一次检测 = N 个 GitHub API 请求；一次同步 = 下载 5~7MB 包 × N + 3 次
    Contents API 写入，全流程 10~60 秒。放在 dispatch 里会把某一次真实调用
    卡死（平台 30s RPC 上限直接杀 worker，1.0.21 的教训）。
    这里用 `asyncio.to_thread`：网络在后台线程，主循环照常读 stdin 应答。

    ## 只有显式打开才会写

    `auto_registry_sync` 默认 false；打开后仍受 `registry_sync_dry_run` 约束
    （默认 true = 只检测不推送）。两个开关都关掉「安全」这一侧是不可能的 ——
    写公开仓库这种事必须由人显式授权。
    """
    last_run = 0.0
    while True:
        await asyncio.sleep(60)
        try:
            if not bool(worker._cfg("auto_registry_sync", False)):
                continue
            hours = float(worker._cfg("registry_sync_interval_hours", 6) or 6)
            interval = max(1.0, hours) * 3600.0
            now = time.time()
            if now - last_run < interval:
                continue
            last_run = now
            await asyncio.to_thread(worker.op_registry_sync, {})
        except Exception:
            # 自动维护失败不该影响任何用户操作；下一次到点再试
            continue


async def star_ticker(worker: "HxcsWorker") -> None:
    """星数后台刷新（1.0.22）。

    为什么用 asyncio.to_thread 而不是在 dispatch 里做（1.0.21 的教训）：
    dispatch 里的刷新（哪怕"惰性"）都会阻塞某一个真实请求 —— 冷缓存实测
    29.6s，贴着平台 30s RPC 上限。后台线程在事件循环等待下一行请求的空档
    跑网络 I/O，dispatch 与它并行，互不阻塞。刷新绝不写 stdout（管道是
    平台按行读 JSON 的唯一通道，线程写会串包 —— 这也是不能用 threading
    随便起线程写响应的原因；这里线程只做网络与内存写入，stdout 只有主循环写）。
    """
    while True:
        await asyncio.sleep(5)
        if not getattr(worker, "_gh_stars_pending", False):
            continue
        worker._gh_stars_pending = False
        try:
            await asyncio.to_thread(worker._refresh_github_stars)
        except Exception:
            pass  # 星数是装饰性数据，任何失败都静默留待下一轮


async def main() -> None:
    worker = HxcsWorker()
    loop = asyncio.get_event_loop()
    ticker = loop.create_task(star_ticker(worker))
    registry_task = loop.create_task(registry_ticker(worker))
    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            request = json.loads(line)
            result = await worker.dispatch(request)
            response = {"id": request.get("id"), "ok": True, "result": result}
        except Exception as exc:
            response = {"id": request.get("id") if "request" in locals() else None,
                        "ok": False,
                        "error": {"code": getattr(exc, "code", "HXCS_ERROR"),
                                   "message": str(exc)}}
        # ★★ 写响应绝不能让进程死（2026-11-23，用户截图「Midea AC LAN」）。
        #
        # 原来直接 `json.dumps(response)`：任何不可序列化的返回值（典型是 HA 的
        # `Undefined` 单例）都会抛 TypeError，而异常发生在主循环里、没有被捕获 ⇒
        # **worker 进程退出**，宿主只看到 stdout EOF，界面显示
        # 「EOF (worker stderr 末尾:Traceback…)」。
        #
        # 一个插件工具的返回值不合法，不该让整个商店/集成运行时下线 —— 那会连带
        # 打死同一进程里的其它工具（catalog_list、integrations_list…）。
        #
        # 两层防护：
        #   ① `default=_json_fallback`：把未知对象写成带类型名的可读标记
        #      （如 `<Undefined>`），信息不丢、也不静默变成 null；
        #   ② 外层 try：连"循环引用/超深结构"这类 default 也救不了的，
        #      退化成一条明确错误，进程继续活着。
        try:
            payload = json.dumps(response, default=_json_fallback)
        except Exception as exc:  # noqa: BLE001
            payload = json.dumps({
                "id": response.get("id"),
                "ok": False,
                "error": {
                    "code": "HXCS_RESPONSE_UNSERIALIZABLE",
                    "message": f"插件返回值无法序列化为 JSON：{type(exc).__name__}: {exc}",
                },
            }, ensure_ascii=False)
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(main())
