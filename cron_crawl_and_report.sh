#!/bin/bash
# 每日采集 + 报告（由 openclaw cron command payload 调用）
# 采集本体跑在持久化 systemd service 里，这里只负责启动、等待、汇总。
set -u
PROJ=/home/hjp/.openclaw/workspace/dev-projects/changsha-zhongkao
UNIT=zhongkao-crawl

# cron command payload 的环境不一定带 DBUS/XDG，systemctl --user 会报
# "Failed to connect to bus" 直接失败 → 显式补齐（无副作用，已存在则跳过）
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/$(id -u)/bus}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

if ! systemctl --user is-active --quiet "$UNIT" && ! systemctl --user show "$UNIT" >/dev/null 2>&1; then
  echo "ERROR: 无法访问 user systemd bus（DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS）" >&2
  exit 1
fi

# 必须 --no-block：Type=oneshot 的 unit，systemctl start 默认会阻塞到作业结束。
# 若调用方（cron/exec session）在此期间被回收，systemd 会取消作业并 SIGTERM 掉
# 正在跑的采集 → 重现「子进程已写库但汇总丢失」的半截状态。
systemctl --user start --no-block "$UNIT"

# 等待完成；service 是 oneshot，max 50 分钟左右
# 注意：不能用 `is-active --quiet` 判断 —— 它对 activating 状态返回退出码 3，
# 会让等待循环立刻退出、读到上一轮的旧报告。必须看 ActiveState 字符串。
while [ "$(systemctl --user show "$UNIT" -p ActiveState --value 2>/dev/null)" = "activating" ]; do
  sleep 30
done

echo "=== unit result ==="
systemctl --user show "$UNIT" -p Result -p ExecMainStatus

cd "$PROJ" || exit 1
python3 - <<'PY'
import json, sqlite3, datetime, pathlib

r = json.load(open("data/crawl_report_latest.json"))
stats = r.get("crawl_stats", {})
val = r.get("validation", {})
hq = r.get("high_quality", {})
review = r.get("review_needed", {})

conn = sqlite3.connect("file:data/college_data.db?mode=ro", uri=True)
cur = conn.cursor()
total = cur.execute("select count(*) from college_rate_data").fetchone()[0]
verified = cur.execute("select count(*) from college_rate_data where verified=1").fetchone()[0]
conf7 = cur.execute("select count(*) from college_rate_data where confidence>=0.7").fetchone()[0]
schools = cur.execute("select count(distinct school_name) from college_rate_data").fetchone()[0]
by_year = dict(cur.execute("select year,count(*) from college_rate_data group by 1"))

print("=== 采集统计 ===")
print(f"耗时 {r.get('elapsed_sec')}s / worker {r.get('workers')}")
print(f"success={stats.get('success')} failed={stats.get('failed')} no_data={stats.get('no_data')}")
print(f"验证: {json.dumps(val, ensure_ascii=False)}")
print(f"高质量: {json.dumps(hq, ensure_ascii=False)}")
print(f"库内总计 {total} 条 / verified {verified} / conf>=0.7 {conf7} / 学校 {schools}")
print(f"分年度: {json.dumps(by_year, ensure_ascii=False)}")
print(f"需人工复核: {review.get('count')} 条")

# 写入当天 memory
today = datetime.datetime.now().strftime("%Y-%m-%d")
mem = pathlib.Path("/home/hjp/.openclaw/workspace/memory") / f"{today}.md"
lines = [
    "",
    f"## 长沙中考升学率数据采集（{today}）",
    "",
    f"- 采集时间: {r.get('crawl_time')}，耗时 {r.get('elapsed_sec')}s，{r.get('workers')} worker",
    f"- 成功 {stats.get('success')} / 失败 {stats.get('failed')} / 无数据 {stats.get('no_data')}",
    f"- 交叉验证: {json.dumps(val, ensure_ascii=False)}",
    f"- 高质量(conf>=0.7) 导出 {hq.get('export_total')} 条，库内总计 {total} 条，verified {verified}",
    f"- 需人工复核 {review.get('count')} 条",
    "",
]
mem.parent.mkdir(parents=True, exist_ok=True)
with open(mem, "a", encoding="utf-8") as f:
    f.write("\n".join(lines))
print(f"memory written: {mem}")
PY
