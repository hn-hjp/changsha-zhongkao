#!/bin/bash
# 手动触发采集（cron 走 cron_crawl_and_report.sh，此脚本供人工/debug 使用）
#
# 注意：不要再用 systemd-run --unit=<name> 的 transient 方式。
# transient unit 与 gateway 进程树同源，exec session 收尾时会被连带 SIGTERM
# （实测两次被杀，journal 显示 code=killed, status=15/TERM），
# 导致子进程已写库但父进程汇总步骤（交叉验证/导出/报告）全丢。
# 正确做法：持久化 unit 文件 ~/.config/systemd/user/zhongkao-crawl.service
set -u
UNIT=zhongkao-crawl
PROJ_DIR=/home/hjp/.openclaw/workspace/dev-projects/changsha-zhongkao

systemctl --user start --no-block "$UNIT"
echo "started unit=$UNIT"
systemctl --user is-active "$UNIT"

# 阻塞等待完成
while systemctl --user is-active --quiet "$UNIT"; do
  sleep 30
done
echo "=== unit result ==="
systemctl --user show "$UNIT" -p Result -p ExecMainStatus
