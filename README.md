# 长沙中考志愿填报推荐系统

基于 2026 年长沙中考数据（满分 630 分）的智能志愿推荐系统，支持：

- 📊 **精准推荐**：根据考生分数、位次、综合素质等第、生物学、地理学等第计算最优志愿
- 🎯 **T因子优化**：语数英三科总分作为同分优先排序依据，提升顶尖考生位次
- 🔒 **数据校验**：自动检测成绩逻辑错误（如语数英+其他科目 > 总分）
- 📈 **WAL并发**：SQLite WAL 模式，支持多人同时查询
- 🌐 **IP统计**：实时访问统计，了解系统使用情况
- 🛡️ **限流保护**：同 IP 每分钟最多 20 次请求

## 文件说明

| 目录/文件 | 说明 |
|-----------|------|
| `src/app_v5.py` | 主程序（Flask 服务） |
| `src/ip_tracker.py` | IP访问追踪 + 连接池管理 |
| `src/rank_update_service.py` | 位次批量更新服务 |
| `src/tiebreak.py` | 同分优先排序算法 |
| `templates/index_v5.html` | 用户端页面 |
| `templates/admin_rank.html` | 管理端页面 |
| `docs/` | 开发文档 |

## 快速启动

```bash
cd /path/to/changsha-zhongkao
pip install flask
python3 src/app_v5.py
# 访问 http://localhost:5199
```

## API 接口

- `POST /api/recommend` - 获取志愿推荐
- `GET /api/schools` - 学校列表
- `GET /api/access_stats` - 访问统计
- `GET /api/data_quality_report` - 数据质量报告

## 数据说明

- 学校基础数据、录取位次数据存储在 `data/changsha_zhongkao_rank.db`
- 第一批次 18 所高中，第二批次 128 所职校/普高
- 2026 年数据持续更新中

## 作者

HNHJP