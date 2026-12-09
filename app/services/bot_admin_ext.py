"""
EmbyPulse 管理增强插件（bot_admin_ext）

不修改 bot_service.py，用 monkey-patch 在 _handle_message 前置拦截新命令，
原生 if/elif 链没有 else 兜底，所以插入是安全的。

补齐的能力：
  /new      一键开户（密码 + 到期 + 并发限额 + VIP + 备注）
  /reset    重置密码
  /renew    手动续期
  /users    账号总览（到期 / 状态）
  /devices  查看某用户的设备
  /bandev   踢掉并移出设备白名单
  /allowdev 把设备加入白名单（开启白名单模式）
  /lockdev  设备白名单开关
  /noplay   直接禁用播放权限
  /banclient 按客户端名封禁（后台线程秒级踢出）
  /unbanclient
  /why      诊断某用户当前为什么还能播

安装：见同目录 README，只需在 main.py 加两行。
"""

import datetime
import logging
import threading
import time

import requests

from app.core.config import cfg
from app.core.database import query_db
from app.services.bot_service import bot

log = logging.getLogger("uvicorn")

# 设备列表的临时缓存：{chat_id: {序号: device_id}}，只用于 /devices 之后的索引操作
_device_cache = {}
ENFORCE_INTERVAL = int(cfg.get("client_ban_interval", 10) or 10)


# ==========================================
# 基础工具
# ==========================================
def _host_key():
    host = (cfg.get("emby_host") or "").rstrip("/")
    key = cfg.get("emby_api_key") or ""
    return host, key


def _emby(method: str, path: str, **kwargs):
    """直连 Emby，和项目原有写法保持一致（不加封装层，避免与 media_adapter 的差异）。"""
    host, key = _host_key()
    if not host or not key:
        raise RuntimeError("未配置 Emby 地址或 API Key")
    url = f"{host}/emby{path}"
    kwargs.setdefault("timeout", 10)
    headers = kwargs.pop("headers", {})
    headers["X-Emby-Token"] = key
    params = kwargs.pop("params", {}) or {}
    params.setdefault("api_key", key)
    res = requests.request(method, url, headers=headers, params=params, **kwargs)
    if res.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {res.status_code} {res.text[:200]}")
    if res.status_code == 204 or not res.content:
        return None
    try:
        return res.json()
    except ValueError:
        return None


def _is_admin(cid: str) -> bool:
    raw = str(cfg.get("tg_chat_id", "") or "")
    ids = [c.strip() for c in raw.replace("，", ",").split(",") if c.strip()]
    return (not ids) or str(cid) in ids


def _say(cid: str, text: str, platform: str = "tg"):
    try:
        bot.send_message(str(cid), text, platform=platform)
    except Exception as e:
        log.error(f"[管理扩展] 发送消息失败: {e}")


def _find_user(name: str):
    users = _emby("GET", "/Users") or []
    for u in users:
        if u.get("Name", "").lower() == name.lower():
            return u
    return None


def _gen_password(n: int = 10) -> str:
    import secrets
    import string
    alphabet = "".join(c for c in string.ascii_letters + string.digits if c not in "IlO0o1")
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _today_plus(days: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=days)).isoformat()


def _policy_of(user: dict) -> dict:
    return user.get("Policy") or {}


def _patch_policy(user_id: str, **changes) -> list:
    """只写目标版本确实存在的字段，避免 4.7~4.10 之间的字段差异导致 400。"""
    user = _emby("GET", f"/Users/{user_id}")
    pol = _policy_of(user)
    for k, v in changes.items():
        pol[k] = v
    try:
        _emby("POST", f"/Users/{user_id}/Policy", json=pol)
        return list(changes)
    except RuntimeError:
        user = _emby("GET", f"/Users/{user_id}")
        pol = _policy_of(user)
        applied = [k for k in changes if k in pol]
        for k in applied:
            pol[k] = changes[k]
        _emby("POST", f"/Users/{user_id}/Policy", json=pol)
        return applied


def _meta(user_id: str):
    rows = query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
    return rows


# ==========================================
# 命令实现
# ==========================================
def _cmd_new(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/new 用户名 [天数] [密码]</code>", platform)
    name = args[0]
    days = int(args[1]) if len(args) > 1 and args[1].isdigit() else 30
    password = args[2] if len(args) > 2 else _gen_password()

    if _find_user(name):
        return _say(cid, f"❌ 用户 <b>{name}</b> 已存在", platform)

    try:
        created = _emby("POST", "/Users/New", json={"Name": name})
        uid = created["Id"]
        _emby("POST", f"/Users/{uid}/Password", json={"Id": uid, "NewPw": password})
        expire = _today_plus(days) if days > 0 else None
        query_db(
            "INSERT INTO users_meta (user_id, expire_date, max_concurrent, is_vip, remark, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (uid, expire, int(cfg.get("default_max_concurrent", 2) or 2), 0, "", datetime.datetime.now().isoformat()),
        )
    except Exception as e:
        return _say(cid, f"❌ 开户失败：{e}", platform)

    _say(
        cid,
        f"✅ <b>开户成功</b>\n"
        f"用户名：<code>{name}</code>\n"
        f"密码：<code>{password}</code>\n"
        f"到期：{expire or '不设到期'}",
        platform,
    )


def _cmd_reset(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/reset 用户名 [新密码]</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    pw = args[1] if len(args) > 1 else _gen_password()
    try:
        _emby("POST", f"/Users/{user['Id']}/Password", json={"Id": user["Id"], "NewPw": pw})
    except Exception as e:
        return _say(cid, f"❌ 重置失败：{e}", platform)
    _say(cid, f"✅ <b>{user['Name']}</b> 新密码：<code>{pw}</code>", platform)


def _cmd_renew(cid, args, platform):
    if len(args) < 2 or not args[1].isdigit():
        return _say(cid, "用法：<code>/renew 用户名 天数</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    meta = _meta(user["Id"])
    base = datetime.date.today()
    if meta and meta["expire_date"]:
        try:
            old = datetime.datetime.strptime(meta["expire_date"], "%Y-%m-%d").date()
            base = max(base, old)
        except Exception:
            pass
    new_date = (base + datetime.timedelta(days=int(args[1]))).isoformat()
    query_db("UPDATE users_meta SET expire_date = ? WHERE user_id = ?", (new_date, user["Id"]))
    try:
        _patch_policy(user["Id"], IsDisabled=False)
    except Exception:
        pass
    _say(cid, f"✅ <b>{user['Name']}</b> 已续期至 {new_date}", platform)


def _cmd_users(cid, args, platform):
    try:
        users = _emby("GET", "/Users") or []
    except Exception as e:
        return _say(cid, f"❌ 读取失败：{e}", platform)
    rows = query_db("SELECT * FROM users_meta") or []
    meta_map = {r["user_id"]: dict(r) for r in rows}
    today = datetime.date.today()
    lines = []
    for u in users[:40]:
        pol = _policy_of(u)
        m = meta_map.get(u["Id"], {})
        if pol.get("IsDisabled"):
            state = "已停用"
        elif m.get("expire_date"):
            try:
                d = datetime.datetime.strptime(m["expire_date"], "%Y-%m-%d").date()
                left = (d - today).days
                state = f"剩 {left} 天" if left >= 0 else "已过期"
            except Exception:
                state = m["expire_date"]
        else:
            state = "无到期"
        star = "⭐" if m.get("is_vip") else ""
        lines.append(f"{star}{u['Name']} — {state}")
    if not lines:
        return _say(cid, "没有用户", platform)
    _say(cid, "👥 <b>账号总览</b>\n" + "\n".join(lines), platform)


def _cmd_devices(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/devices 用户名</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    try:
        all_dev = _emby("GET", "/Devices") or []
    except Exception as e:
        return _say(cid, f"❌ 读取设备失败：{e}", platform)
    devs = [d for d in all_dev if d.get("LastUserId") == user["Id"]]
    if not devs:
        return _say(cid, "该用户还没有设备记录", platform)

    allowed = set(_policy_of(user).get("EnabledDevices") or [])
    cache = {}
    lines = []
    for i, d in enumerate(devs, 1):
        did = d.get("Id", "")
        cache[str(i)] = did
        mark = "✅白名单" if did in allowed else "⬜未授权"
        label = d.get("Name") or d.get("AppName") or "未知设备"
        lines.append(f"{i}. {label} {mark}\n   <code>{did}</code>")
    _device_cache[str(cid)] = cache
    lock = "开" if not _policy_of(user).get("EnableAllDevices", True) else "关"
    _say(
        cid,
        f"📱 <b>{user['Name']}</b> 的设备（白名单模式：{lock}）\n" + "\n".join(lines),
        platform,
    )


def _resolve_device(cid, arg: str) -> str:
    return _device_cache.get(str(cid), {}).get(arg, arg)


def _cmd_bandev(cid, args, platform):
    if len(args) < 2:
        return _say(cid, "用法：<code>/bandev 用户名 序号</code>（先跑 /devices）", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    did = _resolve_device(cid, args[1])
    try:
        pol = _policy_of(_emby("GET", f"/Users/{user['Id']}"))
        allowed = [d for d in (pol.get("EnabledDevices") or []) if d != did]
        _patch_policy(user["Id"], EnabledDevices=allowed)
        _emby("DELETE", "/Devices", params={"Id": did})
        _record_device_ban(user["Id"], did, "device")
    except Exception as e:
        return _say(cid, f"❌ 操作失败：{e}", platform)
    _say(cid, "✅ 已踢下线并移出白名单，该设备需重新授权", platform)


def _cmd_allowdev(cid, args, platform):
    if len(args) < 2:
        return _say(cid, "用法：<code>/allowdev 用户名 序号</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    did = _resolve_device(cid, args[1])
    try:
        pol = _policy_of(_emby("GET", f"/Users/{user['Id']}"))
        allowed = list(dict.fromkeys((pol.get("EnabledDevices") or []) + [did]))
        applied = _patch_policy(user["Id"], EnableAllDevices=False, EnabledDevices=allowed)
    except Exception as e:
        return _say(cid, f"❌ 操作失败：{e}", platform)
    note = "" if "EnabledDevices" in applied else "\n⚠️ 当前 Emby 无 EnabledDevices 字段，仅关闭了“允许所有设备”"
    _say(cid, f"✅ 已加入白名单{note}", platform)


def _cmd_lockdev(cid, args, platform):
    if len(args) < 2 or args[1].lower() not in ("on", "off"):
        return _say(cid, "用法：<code>/lockdev 用户名 on|off</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    on = args[1].lower() == "on"
    try:
        _patch_policy(user["Id"], EnableAllDevices=not on)
    except Exception as e:
        return _say(cid, f"❌ 操作失败：{e}", platform)
    _say(
        cid,
        "🔒 已开启白名单，未授权设备（含重装后的新设备）无法播放" if on
        else "🔓 已关闭白名单，允许所有设备",
        platform,
    )


def _cmd_noplay(cid, args, platform):
    if len(args) < 2 or args[1].lower() not in ("on", "off"):
        return _say(cid, "用法：<code>/noplay 用户名 on|off</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    ban = args[1].lower() == "on"
    try:
        applied = _patch_policy(user["Id"], EnableMediaPlayback=not ban)
    except Exception as e:
        return _say(cid, f"❌ 操作失败：{e}", platform)
    if "EnableMediaPlayback" not in applied:
        return _say(cid, "⚠️ 当前版本无该字段，改用 /lockdev", platform)
    if ban:
        _kick_user(user["Id"])
    _say(cid, "🚫 已禁用播放权限" if ban else "▶️ 已恢复播放权限", platform)


def _cmd_banclient(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/banclient 客户端名</code>，例如 /banclient Infuse", platform)
    name = " ".join(args).strip()
    banned = list(cfg.get("banned_clients") or [])
    if name.lower() not in [b.lower() for b in banned]:
        banned.append(name)
        cfg.set("banned_clients", banned)
    kicked = _enforce_banned_clients(verbose=True)
    _say(
        cid,
        f"🚫 已封禁客户端：<b>{name}</b>\n后台每 {ENFORCE_INTERVAL}s 扫描，命中即踢出。\n"
        f"本次立即踢出 {kicked} 个会话。\n解除：<code>/unbanclient {name}</code>",
        platform,
    )


def _cmd_unbanclient(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/unbanclient 客户端名</code>", platform)
    name = " ".join(args).strip().lower()
    banned = [b for b in (cfg.get("banned_clients") or []) if b.lower() != name]
    cfg.set("banned_clients", banned)
    _say(cid, f"✅ 已解封 {name}\n当前封禁列表：{', '.join(banned) or '空'}", platform)


def _cmd_why(cid, args, platform):
    if not args:
        return _say(cid, "用法：<code>/why 用户名</code>", platform)
    user = _find_user(args[0])
    if not user:
        return _say(cid, "❌ 用户不存在", platform)
    pol = _policy_of(user)
    devices = [d for d in (_emby("GET", "/Devices") or []) if d.get("LastUserId") == user["Id"]]
    sessions = [s for s in (_emby("GET", "/Sessions") or []) if s.get("UserId") == user["Id"]]
    banned = cfg.get("banned_clients") or []
    lines = [
        f"🔍 <b>{user['Name']}</b> 的播放状态",
        f"账号停用：{'是' if pol.get('IsDisabled') else '否'}",
        f"播放权限：{'正常' if pol.get('EnableMediaPlayback', True) else '已关闭'}",
        f"设备白名单：{'开启（仅白名单可播）' if not pol.get('EnableAllDevices', True) else '关闭（所有设备可播）'}",
        f"白名单设备数：{len(pol.get('EnabledDevices') or [])}",
        f"已登记设备：{len(devices)}",
        f"在线会话：{len(sessions)}",
        f"客户端封禁表：{', '.join(banned) or '空'}",
    ]
    if not pol.get("EnableAllDevices", True) and not pol.get("EnabledDevices"):
        lines.append("💡 白名单开着但名单为空，该用户应该完全播不了")
    elif pol.get("EnableAllDevices", True) and not pol.get("IsDisabled"):
        lines.append("💡 当前是“允许所有设备 + 正常播放”，所以换任何播放器都能用")
    _say(cid, "\n".join(lines), platform)


def _cmd_help_ext(cid, platform):
    _say(
        cid,
        "🛠 <b>管理扩展命令</b>\n"
        "/new 用户名 [天数] [密码] — 一键开户\n"
        "/reset 用户名 [新密码] — 重置密码\n"
        "/renew 用户名 天数 — 续期\n"
        "/users — 账号总览\n"
        "/devices 用户名 — 设备列表\n"
        "/bandev 用户名 序号 — 踢设备并移出白名单\n"
        "/allowdev 用户名 序号 — 加入白名单\n"
        "/lockdev 用户名 on|off — 白名单开关\n"
        "/noplay 用户名 on|off — 播放权限\n"
        "/banclient 客户端名 — 封禁某播放器\n"
        "/unbanclient 客户端名 — 解封\n"
        "/why 用户名 — 诊断为什么还能播",
        platform,
    )


# ==========================================
# 设备 / 客户端封禁的执行层
# ==========================================
def _ensure_tables():
    try:
        query_db(
            "CREATE TABLE IF NOT EXISTS device_bans ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, device_id TEXT, "
            "kind TEXT, created_at TEXT)"
        )
    except Exception as e:
        log.warning(f"[管理扩展] 初始化表失败: {e}")


def _record_device_ban(user_id, device_id, kind):
    try:
        query_db(
            "INSERT INTO device_bans (user_id, device_id, kind, created_at) VALUES (?,?,?,?)",
            (user_id, device_id, kind, datetime.datetime.now().isoformat()),
        )
    except Exception as e:
        log.warning(f"[管理扩展] 记录封禁失败: {e}")


def _kick_user(user_id: str):
    try:
        for s in _emby("GET", "/Sessions") or []:
            if s.get("UserId") == user_id:
                try:
                    _emby("POST", f"/Sessions/{s['Id']}/Playing/Stop")
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"[管理扩展] 踢出会话失败: {e}")


def _enforce_banned_clients(verbose: bool = False) -> int:
    """按客户端名封禁。Emby 没有客户端级拒绝能力，只能扫描会话后立即中断。"""
    banned = [b.lower() for b in (cfg.get("banned_clients") or []) if b]
    if not banned:
        return 0
    try:
        sessions = _emby("GET", "/Sessions") or []
    except Exception as e:
        if verbose:
            log.warning(f"[管理扩展] 扫描会话失败: {e}")
        return 0
    killed = 0
    for s in sessions:
        if not s.get("NowPlayingItem"):
            continue
        client = f"{s.get('Client', '')} {s.get('AppName', '')} {s.get('DeviceName', '')}".lower()
        if any(b in client for b in banned):
            try:
                _emby("POST", f"/Sessions/{s['Id']}/Playing/Stop")
                killed += 1
                log.info(f"[管理扩展] 已中断被封客户端会话: {s.get('UserName')} / {s.get('Client')}")
            except Exception as e:
                log.warning(f"[管理扩展] 中断失败: {e}")
    return killed


def _client_ban_loop():
    while True:
        try:
            if cfg.get("enable_client_ban", True):
                _enforce_banned_clients()
        except Exception:
            pass
        time.sleep(max(5, ENFORCE_INTERVAL))


# ==========================================
# 命令分发
# ==========================================
_HANDLERS = {
    "/new": _cmd_new,
    "/reset": _cmd_reset,
    "/renew": _cmd_renew,
    "/users": _cmd_users,
    "/devices": _cmd_devices,
    "/bandev": _cmd_bandev,
    "/allowdev": _cmd_allowdev,
    "/lockdev": _cmd_lockdev,
    "/noplay": _cmd_noplay,
    "/banclient": _cmd_banclient,
    "/unbanclient": _cmd_unbanclient,
    "/why": _cmd_why,
}


def handle_command(text: str, cid: str, platform: str = "tg") -> bool:
    """返回 True 表示该消息已被本扩展消费，不再交给原有分发链。"""
    if not text.startswith("/"):
        return False
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    is_help = cmd == "/helpadmin"
    handler = _HANDLERS.get(cmd)
    if not is_help and not handler:
        return False
    if not _is_admin(cid):
        _say(cid, "⛔ 无权限", platform)
        return True
    if is_help:
        _cmd_help_ext(cid, platform)
        return True
    try:
        handler(cid, args, platform)
    except Exception as e:
        log.exception("[管理扩展] 命令执行异常")
        _say(cid, f"❌ 执行出错：{e}", platform)
    return True


# ==========================================
# 安装：monkey-patch，不动 bot_service.py
# ==========================================
def _patch_notifier():
    notifier = bot.notifier
    if getattr(notifier, "_admin_ext_installed", False):
        return
    original = notifier._handle_message

    def patched(text, cid, platform="tg"):
        try:
            if handle_command(text or "", str(cid), platform):
                return
        except Exception:
            log.exception("[管理扩展] 前置拦截异常，回落到原生分发")
        return original(text, cid, platform)

    notifier._handle_message = patched
    notifier._admin_ext_installed = True
    log.info("🛠 [管理扩展] 已挂载：开户/改密/设备白名单/客户端封禁")


def install():
    _ensure_tables()
    _patch_notifier()

    # 面板里改配置会 bot.stop() -> bot.start()，若 start 重建了 notifier 需要重新挂载
    if not getattr(bot, "_admin_ext_start_patched", False):
        original_start = bot.start

        def start_patched(*args, **kwargs):
            result = original_start(*args, **kwargs)
            _patch_notifier()
            return result

        bot.start = start_patched
        bot._admin_ext_start_patched = True

    if not getattr(bot, "_admin_ext_thread", False):
        bot._admin_ext_thread = True
        threading.Thread(
            target=_client_ban_loop, daemon=True, name="ClientBanThread"
        ).start()
