# 基于官方镜像加一层，不改原项目文件
FROM zeyu8023/emby-stats:latest

COPY app/services/bot_admin_ext.py /app/app/services/bot_admin_ext.py
COPY patch_main.py /tmp/patch_main.py

# 幂等：已打过就跳过
RUN python /tmp/patch_main.py /app/app/main.py
