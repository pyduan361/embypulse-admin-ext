"""给 EmbyPulse 的 main.py 打补丁，幂等，重复执行安全。

用法：python patch_main.py /app/app/main.py
"""

import pathlib
import sys

path = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/app/app/main.py")
if not path.exists():
    print(f"找不到 {path}")
    sys.exit(2)

src = path.read_text(encoding="utf-8")

if "bot_admin_ext" in src:
    print("已经打过补丁，跳过")
    sys.exit(0)

target = "    bot.start()\n"
if target not in src:
    print("⚠️ 未找到 lifespan 里的 bot.start() 调用点，请手动在 bot.start() 之后加两行：")
    print("    from app.services import bot_admin_ext")
    print("    bot_admin_ext.install()")
    sys.exit(3)

inject = (
    "    from app.services import bot_admin_ext\n"
    "    bot_admin_ext.install()\n"
)
src = src.replace(target, target + inject, 1)
path.write_text(src, encoding="utf-8")
print("✅ 补丁完成：已在 bot.start() 之后挂载管理扩展")
