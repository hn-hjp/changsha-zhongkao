"""
长沙中考多源采集系统
=============================

子模块：
- source_discovery: 数据源发现器（搜索+注册）
- multi_source_crawler: 多源爬虫引擎
- cross_validator: 交叉验证器
- quality_scorer: 质量评分器
- integrated_crawl_manager: 增强调度器（整合全流程）

使用示例：
```python
from multi_source.integrated_crawl_manager import IntegratedCrawlManager, CrawlConfig

# 方式1：完整流程
config = CrawlConfig(year=2025, auto_import=True)
manager = IntegratedCrawlManager(config)
result = manager.run_full_pipeline(year=2025)
print(result.summary())

# 方式2：仅爬取（不入库）
manager = IntegratedCrawlManager()
result = manager.run_crawl_only(year=2025)
print(result)

# 方式3：仅发现源
manager = IntegratedCrawlManager()
result = manager.run_discovery_only(year=2025)
print(result)
```

依赖安装：
  pip install requests lxml pymupdf
"""

from .source_discovery import SourceRegistry, SourceDiscoverer, SourcePriority, DataType, DataSource
from .multi_source_crawler import MultiSourceCrawler, RawRecord, NormalizedSchoolRecord, HTMLTableParser, PDFParser
from .cross_validator import CrossValidator, ValidationReport, DataPointKey, DataPointValue, ValidationResult
from .quality_scorer import QualityScorer, IngestionDecision, QualityScore, DataPointQuality
from .integrated_crawl_manager import IntegratedCrawlManager, CrawlConfig, CrawlPipelineResult

__all__ = [
    "SourceRegistry", "SourceDiscoverer", "SourcePriority", "DataType", "DataSource",
    "MultiSourceCrawler", "RawRecord", "NormalizedSchoolRecord", "HTMLTableParser", "PDFParser",
    "CrossValidator", "ValidationReport", "DataPointKey", "DataPointValue", "ValidationResult",
    "QualityScorer", "IngestionDecision", "QualityScore", "DataPointQuality",
    "IntegratedCrawlManager", "CrawlConfig", "CrawlPipelineResult",
]
