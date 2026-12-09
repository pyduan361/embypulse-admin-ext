# EmbyPulse 管理增强补丁

在 EmbyPulse 上补齐 FlixPilot 有、而它没有的那部分能力。**不改原项目任何源码**，用一层镜像 + monkey-patch 实现，官方更新后重建镜像即可。

---

## 先纠正一个前提

我读了源码，EmbyPulse 的实际能力比它 README 写得多。你之前说的几个问题，有的是真缺，有的在它这儿根本不存在：

| 你提的问题 | EmbyPulse 实情 | 本补丁 |
|---|---|---|
| 绑定要绑定码 | **没有绑定机制**。bot 只对配置里 `tg_chat_id` 白名单开放，普通用户消息直接被丢弃，谈不上绑定 | 不需要，问题不存在 |
| 机器人不能改密码 | 真缺。bot 只有 `/search /stats /now /check` 等只读命令 | `/reset` |
| 不能一键开户 | Web 端有（`/api/manage/user/new`），**bot 端没有** | `/new` |
| 播放器禁用像摆设 | 真缺。风控只监控**并发数**，超限仅告警 + 封账号，`ban_user` 也只设 `IsDisabled`，没有任何设备/客户端级能力 | `/lockdev` `/bandev` `/noplay` `/banclient` |

所以这个补丁的重点很集中：**把 Web 端的用户管理搬到 bot 里，再补一套设备/客户端封禁**。

## 加了什么

| 命令 | 作用 |
|---|---|
| `/new 用户名 [天数] [密码]` | 开户，写 `users_meta`（到期、并发、VIP） |
| `/reset 用户名 [新密码]` | 重置密码，不给就随机生成 |
| `/renew 用户名 天数` | 在原到期日上叠加，并自动解停 |
| `/users` | 账号总览，带剩余天数和 VIP 标记 |
| `/devices 用户名` | 设备列表，标注是否在白名单 |
| `/bandev 用户名 序号` | 踢下线 + 移出白名单 + 删设备 |
| `/allowdev 用户名 序号` | 加白名单，自动开启白名单模式 |
| `/lockdev 用户名 on\|off` | 设备白名单开关 |
| `/noplay 用户名 on\|off` | 直接关播放权限 |
| `/banclient 客户端名` | 按播放器名封禁，后台每 10 秒扫描并踢出 |
| `/unbanclient 客户端名` | 解封 |
| `/why 用户名` | 诊断「为什么他现在还能播」 |
| `/helpadmin` | 命令速查 |

## 为什么「禁播」这次会生效

分三层，越往下越硬：

1. **`/banclient`** —— 后台线程每 10 秒扫 `/Sessions`，命中客户端名立刻中断播放。这是「秒级踢出」而不是「拒绝连接」，因为 Emby 本身没有客户端级防火墙。适合「不许用 Infuse」，代价是对方会反复重试、你这边反复踢。
2. **`/lockdev` + `/allowdev`** —— 关掉 `EnableAllDevices`，只允许名单里的 DeviceId。**重装 App 生成的新 DeviceId 不在名单里，天然进不来**。这是 Emby 原生能力，最靠得住。
3. **`/noplay`** —— `EnableMediaPlayback=false`，直接剥夺播放权限，客户端连起播都做不到。封人不封客户端。

不想让他播但还想让他登录看片库，用第 2 层；想彻底停掉，用第 3 层。

## 安装

> **先做一件事**：确认面板设置里的 Telegram `chat_id` 白名单已填好。EmbyPulse 的 bot 权限完全依赖这个白名单，**留空等于对所有人开放**——任何人搜到你的 bot 都能发 `/new` 开户。补丁沿用了同一套判断，不会比面板本身更宽松。

```bash
cd embypulse-patch

# 1. 确认 Emby 数据目录可写（关键）
vi docker-compose.yml   # 改 EMBY_DATA_DIR，并保持 :rw

# 2. 构建（基于官方镜像打补丁）
docker compose build

# 3. 停掉原来的容器，再用新镜像起
docker stop emby-pulse && docker compose up -d

# 4. 看日志确认挂载成功
docker compose logs -f | grep 管理扩展
```

出现 `🛠 [管理扩展] 已挂载` 就说明生效了。

> **必须注意**：官方 compose 里 `/emby-data` 挂的是 `:ro`（只读）。但 EmbyPulse 自己的 `users_meta` 表就写在这个库里，只读状态下**连它原本的建号功能都是坏的**。补丁里改成了 `:rw`，如果你原来的部署也是 `:ro`，建号失败就是这个原因。

## 手工安装（不想用 Dockerfile）

把 `app/services/bot_admin_ext.py` 拷进容器的 `/app/app/services/`，然后改 `/app/app/main.py`：

在 `lifespan` 函数里，`bot.start()` 的下一行加两行（注意缩进四个空格）：

```python
    bot.start()
    from app.services import bot_admin_ext
    bot_admin_ext.install()
```

然后重启容器。但这样容器一重建就丢，建议还是用 Dockerfile。

## 工作原理

原 `_handle_message` 是一条线性 `if / elif` 链，**没有 else 兜底**，未知命令静默忽略。补丁的做法是：

```python
original = notifier._handle_message
def patched(text, cid, platform="tg"):
    if handle_command(text, cid, platform):   # 命中扩展命令就消费掉
        return
    return original(text, cid, platform)      # 否则原样交给原生分发
notifier._handle_message = patched
```

好处是原文件一行不动，升级 EmbyPulse 时不会有合并冲突。另外也包了 `bot.start()`——因为你在面板里改机器人配置时它会 `stop()` 再 `start()`，如果重建了 notifier，补丁会自动重新挂上。

## 已知限制

- **客户端封禁是反应式的**：`/banclient` 靠轮询踢人，最多有 10 秒延迟，且对方会看到「播放被中断」而不是「连接被拒」。要真正做到连接层拒绝，只能在网关按 UA 拦，那需要过反代的流量。
- **Emby 字段有版本差异**：`EnabledDevices` 在部分版本里不存在，代码做了降级——会关掉「允许所有设备」但无法精确白名单，命令回复里会明确提示。
- **只验证了语法和命令注册**：我没有你的 Emby 和 EmbyPulse 环境，`py_compile` 通过、12 个命令与实现一一对应，但真实接口行为需要你第一次跑 `/why` 和 `/devices` 时确认。
- **`/users` 最多列 40 个账号**，避免 TG 消息超长被截断。

## 许可证提醒

EmbyPulse 是 **MIT + 附加条款**：二次开发必须开源、必须保留原项目版权声明与仓库链接、禁止闭源封装和商用。所以你基于它改出来的东西**不能卖**，也**必须公开**。

这个补丁文件本身也遵守同样条款，保留 EmbyPulse 的署名即可。
