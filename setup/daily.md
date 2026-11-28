# 日常任务
云端任务启动时，从远端最新的 claude/research-daily 分支开始，始终向同一分支归档。先确认当前分支和远端最新提交。首次本地测试可在当前分支运行，不需要推送。
1. 运行 python scripts/daily.py --check。读取 config/watchlist.csv 中启用的行。获取新加坡的当前日期，每个市场只用此日期以前已收盘的最后交易日，以符合早上 07:30 的日报口径。结合交易所日历或可靠来源核实数据日期。周末和节假日允许返回上一交易日；如应有更新却只取得旧行情，记录 unavailable，注明最后可见日期。停牌、未发布净值按实际状态处理。
2. 数据源由自选池决定。Yahoo Finance 标的打开 https://finance.yahoo.com/quote/<quote_symbol>/history/ 对应的历史行情表，也可用同一供应商的地区站。核对证券全名、币种、当地交易日及最近正常交易时段的 Close，忽略盘中价、盘后价及 Adj Close。首次接入、最新值异常或发生拆股时，与交易所/发行人/第二行情源对照；无法确认则记 unavailable。取原始交易日收盘价时，如历史 Close 已因后续拆股重述，须查原始来源，不把重述值冒充原始价。在日报提供每条价格的直接来源链接及交易日期。来源不可达、日历或日期不能确认时给出具体缺口。Alpha Vantage 标的各查一次 TIME_SERIES_DAILY，只传 symbol、outputsize=compact。仅提取最后一个符合日期条件的原始收盘价，不用调整收盘价代替。原始数字直接从工具返回读取。来源报错或结果截断到无法核对时记录 unavailable，并注明原因。未配置的供应商不得静默替换。基金净值的采集适配完成前保持关闭。
3. 创建临时 inbox/batch.json，UTF-8 JSON 数组，每个启用标的一条。成功字段 id,status="ok",symbol,currency,date（当地 YYYY-MM-DD）,close（十进制字符串）,source（同自选池）。失败字段 id,status="unavailable",reason。比如 US-NVDA 的 symbol 是 NVDA，source 是 Alpha Vantage。不可填示例价或推测数据。
4. 执行 python scripts/daily.py --input inbox/batch.json。若系统只有 python3 则用 python3。退出码 0 表示行情全部成功，2 为已生成部分或失败报告，其他非零表示验证失败。验证失败时保留日志，不发布不一致记录。如发现旧行情被供应商更正，标明差异供核对。
5. 对已配齐并保持更新的 history/<id>/ 标的运行 python scripts/forecast.py --id <id>。预测程序的输出追加到本次日报：模型概率（null 显示“样本外未优于基准”）、基准率、样本外 Brier 与验证窗口数。不能计算时保留原因。重复跑日报会先重新生成报价表，再从原始预测台账渲染同一预测段。预测留档后不得改写。
6. 按 setup/research.md 完成逐标的公告核查、20日下探风险和组合集中度摘要，含数据覆盖统计。即使全部报价失败也完成能核实的公告分析。
7. 云端运行只提交 state/ 和 reports/ 下合法行情、预测与报告的变动，推送回 claude/research-daily。其他修改或密钥不提交。推送被拒绝或分支落后时不强推，重新读取远端并重跑。仅确认远端提交可见后报告归档成功。输出报告路径、Git 提交号、成功/失败标的数和各标的行情日期；有不可用标的须注明。
