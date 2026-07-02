# 长沙中考爬虫 URL 配置说明

> ⚠️ **重要发现**：jyj.changsha.gov.cn 仅支持 **HTTP (端口80)**，HTTPS (443) 的 SSL 证书无效。
> 所有 URL 必须使用 `http://` 前缀！

---

## 一、长沙中考数据官方发布规律

### 官方发布规律

长沙中考数据通常在以下时间发布：
- **成绩查询**：7月初（通常7月3日）
- **各校录取分数线**：7月中下旬
- **两分段表**：7月初（与成绩同步）

官方发布平台：
- 长沙市教育局官网 `http://jyj.changsha.gov.cn`（**仅HTTP**）
- "长沙教育" 微信公众号
- 长沙晚报、潇湘晨报等本地媒体

### ⚠️ 网络访问重要提示

```bash
# ✅ 可用（HTTP）
curl -s http://jyj.changsha.gov.cn/...

# ❌ 失败（HTTPS - CDN SSL证书无效）
curl -s https://jyj.changsha.gov.cn/...
```

---

## 二、已确认的真实 URL

### 2.1 两分段表（HTML + XLS附件）

| 年份 | 指南页URL（HTML） | 分段表附件 | 文件类型 |
|------|-----------------|-----------|---------|
| **2025** | `http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202507/t20250703_11904863.html` | 参考新闻报道中的XLS链接 | HTML+附件 |
| **2024** | `http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202407/t20240703_11614875.html` | 同上 | HTML |
| **2023** | 参考潇湘晨报/家长100论坛 | 参考voc.com.cn XLS | XLS |

**2025年指南页关键内容**：
- 标题：2025年长沙市城区中考成绩发布及志愿填报指南
- 包含：成绩查询方式、复核申请、志愿填报指导、招生录取规则
- 附件1：中考成绩复核申请表 (DOCX)
- 附件2：高中学校招生录取批次 (DOCX)
- **分段表XLS** 需从指南页内附件或新闻报道链接下载

### 2.2 各校录取分数线公示

| 年份 | URL（已确认） | 说明 |
|------|-------------|------|
| 2025 | `http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202507/t20250703_11904863.html` | 与指南同一页 |
| 2024 | `http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/202407/` | 目录页 |

### 2.3 历史档案索引页

- 初中招生：`http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/czzs_1202/`
- 高中招生：`http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/gzzs_1202/`
- 中考中招：`http://jyj.changsha.gov.cn/zsks_1202/zszc_1202/xxzs_1202/`
- 初中毕业学业水平考试：`http://jyj.changsha.gov.cn/zsks_1202/ksxx_1202/czbyxyks/`
- 普通高中学业水平考试：`http://jyj.changsha.gov.cn/zsks_1202/ksxx_1202/gzbyxyspks/`

---

## 三、快速定位真实 URL 的方法

### 方法1：Google/百度搜索
```
site:jyj.changsha.gov.cn 2025 中考 分数段
site:jyj.changsha.gov.cn 2025 高中 录取 分数线
```

### 方法2：查看网站结构
1. 访问 `https://jyj.changsha.gov.cn/xxgk/`
2. 找"中考专栏"或"招生考试"
3. 逐年查找历史公告

### 方法3：查看历年规律
长沙中考 URL 常见路径模式：
```
/xxgk/zkzz/[年份]/[文件]
/zfxxgk/zkzz/[年份]/
/xxgk/znbm/zkzz/[年份]/
```

---

## 四、填入方法

找到真实 URL 后，修改 `crawl_phase2.py` 中的 `SOURCES` 配置：

```python
SOURCES = {
    "official": {
        "name": "长沙教育局官网",
        "enabled": True,
        "priority": 0,
        "urls": {
            "segment_table": "https://[实际URL]",
            "school_lines": "https://[实际URL]",
            "archive_index": "https://jyj.changsha.gov.cn/xxgk/zkzz/",
        }
    },
    "pdf_official": {
        "name": "教育局PDF公告",
        "enabled": True,
        "priority": 2,
        "urls": {
            "2025": "https://[实际PDF_URL]",
            "2024": "https://[实际PDF_URL]",
            "2023": "https://[实际PDF_URL]",
            "2022": "https://[实际PDF_URL]",
            "2021": "https://[实际PDF_URL]",
            "2020": "https://[实际PDF_URL]",
        }
    },
}
```

---

## 五、备用数据源（可替代官方）

| 来源 | URL | 说明 |
|------|-----|------|
| 湖南省人民政府 | `https://www.hunan.gov.cn/` | 可能转载 |
| 长沙晚报 | `https://www.icswb.com/` | 本地媒体存档 |
| 家长100论坛 | `https://www.jiazhang100.cn/` | 中考志愿家长论坛 |
| 小程序/公众号 | "长沙教育"官方公众号 | PDF通常同步发布 |

---

## 六、网络可用后的验证步骤

```bash
# 1. 验证URL可访问
curl -I "[填入的URL]" --max-time 10

# 2. 验证返回内容包含数据
curl -s "[填入的URL]" | grep -i "分段\|位次\|分数"

# 3. 测试爬虫
python3 crawl_phase2.py crawl

# 4. 触发历史补全
python3 crawl_phase2.py full
```

---

## 七、当前已实现的备用方案

即使官方URL暂时无法访问，系统仍可通过以下方式获取数据：

1. **PDF文件导入**：`data/watch_incoming/` 目录放入PDF即可自动解析
2. **Excel/CSV导入**：管理后台 `/admin/rank` 上传文件
3. **手动录入**：冲突队列中支持手动确认数据

---

**生成时间**：2026-06-26
**建议**：找到真实URL后发给我，我帮你更新到代码里。
================================================================================
📐 招生计划动态修正模型（志愿推荐算法升级）
================================================================================

## 一、问题背景

长沙中考志愿推荐系统现有算法基于"3年历史平均位次(avg_rank)"进行冲稳保判断。
但各校每年的统招计划(recruit_quota)会扩招或缩招，直接影响录取位次：

  • 扩招(+20%) → 录取门槛下降(容易) → 历史avg_rank偏高估计难度
  • 缩招(-20%) → 录取门槛上升(困难) → 历史avg_rank偏低估计难度

现有数据：
  - school_rank_year.recruit_quota: 2025/2026已完整，2024为NULL
  - 2025第一批次总计划: 11,555（12校）
  - 2026第一批次总计划: 12,755（14校）→ 扩招10.4%（主要是新增2所学校）

## 二、核心公式

### 2.1 学校维度修正
  R_adj = avg_rank × (Q_avg / Q_curr)
  
  其中：
    R_adj  = 修正后等效录取位次
    avg_rank = 3年均值（历年录取位次的典型值）
    Q_avg   = 3年均计划数（历年计划均值）
    Q_curr  = 当年实际计划数
  
  含义：
    Q_curr > Q_avg（扩招）→ R_adj < avg_rank → 更容易录取 → 概率上调
    Q_curr < Q_avg（缩招）→ R_adj > avg_rank → 更难录取  → 概率下调

### 2.2 修正系数
  K_quota = Q_curr / Q_avg（学校维度扩缩招系数）
  S_batch = Q_curr_year / Q_prev_year（批次维度扩缩招系数）

### 2.3 概率修正
  P_adj = P_base × (Q_curr / Q_avg)（当Q_curr != Q_avg时）

## 三、志愿配额动态调整

系统根据整体扩缩招趋势调整冲/稳/保志愿配额：

  S_batch > 1.10（扩招>10%）: 冲+1 / 稳不变 / 保-1
  S_batch > 1.05（扩招>5%） : 标准配比（4:5:3 for 二批）
  S_batch < 0.95（缩招>5%） : 冲-1 / 稳不变 / 保+1（保守策略）

## 四、数据更新流程

1. 爬虫抓取jyj.changsha.gov.cn当年各校统招计划
2. 写入school_rank_year.recruit_quota（2025/2026已有）
3. 批量计算school_rank_stat.avg_quota（3年均值）
4. 推荐API读取当年计划 + avg_quota → 计算R_adj → Δ修正 → 概率修正

## 五、实现状态

[X] 数据层: recruit_quota字段已存在于school_rank_year（2025/2026完整）
[ ] 数据层: school_rank_stat.avg_quota字段（需新建）
[ ] 模型层: R_adj计算（compute_delta_v2）
[ ] 模型层: 概率修正系数
[ ] 推荐层: 集成到recommend_schools
[ ] 配比层: 动态配额调整
[ ] 爬虫层: 更新rank_update_service.py抓取当年计划

