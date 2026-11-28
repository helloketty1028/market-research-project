# 四市场盘后研究
用中文。编辑和运行本项目时先读 README.md。市场代码 US、SG、HK、CN 分别指美国、新加坡、香港、中国内地。标的代码保留前导零。
日常工作按 setup/daily.md 执行。所有时间明示时区。只处理 enabled=yes。相同交易日不产生重复行情。收盘价、总收益及不同份额净值分别存储。
历史或来源未验证时，准确说明缺口。概率必须有可复算的模型版本、期限、收益口径、数据截止时间和样本外评估。历史频率与模型预测分别标注。
此项目用于行情和研究。仅使用行情查询权限。密钥只通过连接器授权。生产定时任务仅写 state/、reports/，以及由 scripts/daily.py 追加的 history/（只追加新交易日，不改写已有日期）。

每日分析范围以 config/watchlist.csv 的 enabled=yes 为准。quote_symbol 是供应商查询代码；归档 symbol 始终使用原表 symbol。报价完成后执行 setup/research.md 的新闻、风险和结果验收。行情、新闻检索、历史风险和预测分别标明可用状态；某一项失败时继续其余项。

早晚任务按 setup/session-cycle.md 的 AM 或 PM 入口运行，美股场景、多周期区间和风险卡按 setup/macro.md，任务提示词全文在 setup/job-prompts.md。07:30 AM 继续执行原日报；19:30 PM 单独归档。盘前一日预测和原20日预测使用独立台账，按各自到期日评分。
