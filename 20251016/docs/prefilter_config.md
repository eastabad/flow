# 初评（实时预过滤）配置说明

该页面描述 data/score_filters_prefilter.json 的配置项。该配置仅用于“初评”（基于实时 flow 数据、无 details）阶段的通过/拦截判断；最终评分仍使用 data/score_filters.json。

建议默认策略（已经内置到 data/score_filters_prefilter.json）：
- min_total_score: 45（实时信号门槛适中）
- signal_levels: ["strong","medium"]（允许强/中级别）
- include_tags_any: ["sweep","unusual","highly_unusual","opening","block"]（至少命中其一）
- oi_ratio_levels: []（不要求 OI 比例等级）
- trend_levels: []（不要求趋势等级）
- use_oi_change_filter: false（不依赖 OI 当日增减判断）
- use_iv_co_move: false（不依赖 IV 同向）

字段详解：
- min_total_score: 初评通过的最低总分（详见 src/option_scoring.py 计分规则）。
- signal_levels: 允许的信号强度等级（"strong"/"medium"/"weak"），空数组表示不限制。
- include_tags_any: 需命中标签集中的任意一个（标签从评分备注中解析，如 sweep/unusual/opening/block）。空数组表示不限制。
- exclude_tags_any: 命中该集合中的任意标签则拦截。
- oi_ratio_levels: 允许的 OI 比例等级（"strong"/"medium"/"weak"/"unknown"）。为空则不限制。
- trend_levels: 允许的趋势等级（"strong"/"medium"/"weak"/"none"/"unknown"）。为空则不限制。
- include_notes_contains: 评分备注需包含这些关键字中的任意一个；为空则不限制。
- exclude_notes_contains: 评分备注包含这些关键字中的任意一个即拦截。
- use_oi_change_filter: 是否启用 OI 当日变化过滤（与下列阈值配合）。
  - oi_change_min_abs: OI 绝对变化阈值（>= 才通过）。
  - oi_change_min_ratio: OI 变化占成交量比例阈值（>= 才通过）。
  - oi_change_direction: 方向限制（positive/negative/any）。
  - oi_change_require_known: 若无法判断（unknown）是否拦截。
- use_iv_co_move: 是否启用 IV 同向过滤；
  - iv_same_direction_required: 当 OI>0 时要求 IV>0；当 OI<0 时要求 IV<0。

热加载
- 评分进程会自动监控该文件的修改时间并热加载，无需重启。

启用/路径
- 环境变量：
  - PREFILTER_ENABLE=1（默认开启）
  - PREFILTER_FILTER_FILE=/路径/到/score_filters_prefilter.json（默认使用 data/score_filters_prefilter.json）

调试/统计
- 日志关键字："prefilter passed" / "prefilter not passed"
- 数据库统计（最近15分钟拦截数）：
  sqlite3 logs/pool.db "SELECT status,COUNT(*) FROM flow_details WHERE fetched_at >= datetime('now','-15 minutes') GROUP BY status;"
  其中 error='prefilter_failed' 表示被初评拦截。
