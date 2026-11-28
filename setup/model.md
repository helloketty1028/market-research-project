# 20 日模型开通与复盘
准备每只股票或 ETF 的连续日频、本币、含分红再投资与拆股调整的总收益序列。默认建议至少五年；实际以程序返回的独立间隔验证窗口数为准。Alpha Vantage 免费原始 close 用于报价验收。未经核实的复权因子或单纯 raw close 不应用作下列 level。
为每个标的建 history/US-NVDA/（替换代码）：
* total_return.csv 两列 date,level，按日期升序，level 是总收益指数或等价复权序列，数值为正，同一基准，最新一天与 07:30 报价日期一致。
* sessions.csv 一列 date，使用独立交易日历，覆盖历史起点至未来至少 60 日。日期均为当地 ISO 日期。程序要求每个交易日有一个观测，停牌、缺失时暂停；这条限制应保留到为停牌单独定义收益口径。
* source.json 例如 {"basis":"total_return","source":"填写实际总收益数据产品","calendar_source":"填写实际市场交易日历来源"}。记录币种、调整口径；回补数据在预测时必须已经可用。历史文件版本需随数据更新按日保留，或引用供应商可回放的快照。
首次准备：在本机运行 py -3 -m pip install -r requirements.txt，再用 py -3 scripts/history.py backfill（默认回补约10年，可加 --id、--years）生成上述文件，然后 py -3 scripts/forecast.py --id <id>。回补数据来自 Yahoo Finance chart API：total_return.csv 用供应商的 adjclose（分红+拆股调整，未独立核实），之后每日用同一次返回里的 adjclose 比值连乘延长，避免供应商重设基准造成断点；risk_bars.csv 用拆股调整、不含分红调整的 close/low。sessions.csv 由 exchange_calendars 生成；供应商缺失、连续不超过2个交易日的场次从 sessions.csv 剔除并记入 source.json 的 gaps.excluded_sessions（不填补、不估算），更长的缺口截断历史。sessions.csv 剩余覆盖不足60个交易日时运行 python scripts/history.py calendar。缺 numpy/scikit-learn 时 forecast.py 改用 base20-py-v1，只发布基准率，另建台账。在云端运行同一模型，环境的 Setup script 也应安装同一依赖，并验证云端能读取更新后的历史、日历。私有历史库或云盘需有明确读取权限及稳定同步方式。模板的 daily job 只更新原始报价。未接入历史数据更新前请按阶段一运行。
模型固定 H=20。特征是过去20日对数收益和波动率；训练标准化和逻辑回归只使用当时已到期的标签。样本外起点每20个交易日取一个，用前段训练，逐次向前滚动。对照基准是同一训练窗口中正收益标签的比例。至少252个已到期训练标签和30个不重叠的测试区间。Brier 越低越好；候选模型未优于基准则只发布历史基准率。这些是初始工程参数，不是显著性检验。只有样本外改进在其他时段仍稳健、概率分组误差可接受时，才考虑依赖其数值。
预测和到期结果按模型版本分别存储在 state/forecasts/<id>/lr20-v1/ 和其 outcomes/。同一源日期重复调用保留首次预测时间和概率。日常只运行成熟模型。每月人工或用 Claude 读取同名预测与结果，统计已到期数、样本外和真实前瞻 Brier、历史基准 Brier、概率分组的实际频率。实时记录的相邻标签重叠，另用每20个交易日一个起点复核。按市场、资产类别分别查看，样本太少先留空。6个月后再评估是否增加60日模型。变更模型须另起版本。
场外基金另设估值日、份额、分配和净值实际披露时间，确认数据源后写单独适配器。当前股票/ETF的交易日历模型不直接用于场外基金。
