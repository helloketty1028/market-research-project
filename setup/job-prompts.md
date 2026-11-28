# 定时任务提示词全文（待用户确认后再替换触发器）

当前触发器：早报 08:00、晚报 18:00（CRON_TZ=Asia/Shanghai，与新加坡时间相同，周一至周五）。仓库文档里写的 07:30 / 19:30 是旧设计时间；以下提示词按触发器的实际时间写。18:00 SGT 时新加坡收盘约 1 小时，Yahoo 偶有滞后，所以亚洲评分允许“待补评”，下次补。

---

## AM 早报（08:00 SGT）：美股前一晚盘后打分 + 亚洲盘前封存 + 九标的日报

```
执行 AM 早报。使用 helloketty1028/market-research-project 远端 claude/research-daily 分支的最新提交，并作为输出分支。读取 CLAUDE.md、setup/session-cycle.md 的 AM 流程和 setup/macro.md。

1. 亚洲盘前封存（先做、先推送）：按 session-cycle.md 为今天开盘的亚洲标的封存 oc-sign-v1 一日预测，推送并确认远端提交。

2. 美股前一晚盘后打分（主线）：
   a. 运行 python scripts/macro.py fetch --out state/macro/<新加坡日期>-AM.json，得到前一晚收盘后的指标快照。
   b. 运行 python scripts/macro.py score --snapshot state/macro/<新加坡日期>-AM.json，给所有到期的场景判断打分（1 日场景延续、5 日和 20 日的实际涨跌、最大回撤、操作规则是否有效）。
   c. 运行 python scripts/ranges.py score --markets US，给到期的 QQQ 1 周 / 1 个月 / 3 个月区间打分。
   d. 按 session-cycle.md 结算 QQQ 的 oc-sign-v1 一日预测。
   e. 运行 python scripts/ranges.py issue --ids US-QQQ，以刚收盘的美股交易日为起点封存 QQQ 新区间。
   f. 对照昨晚 PM 封存的场景（state/scenario-calls/<美股交易日>/scn-v1.json）写复盘：昨晚判断是哪一档，收盘后重算是哪一档，是否延续；如果变了，说明是哪几条标准变化引起的（VIX、恐慌贪婪、HY 利差、HYG/JNK、DXY、10Y、SPY 对 RSP、IWM、板块广度），附数据日期。
   g. 没命中的区间或场景，归因到：突发事件（附新闻发布时间和链接）、波动率突变、数据问题、模型偏差；不能证明的写“可能原因”。

3. 恐慌贪婪指数若脚本取不到，用 web fetch 打开 https://edition.cnn.com/markets/fear-and-greed 核对，能读到数值才写进快照的 manual.FNG（含 score、rating、as_of、url），否则写 Data unavailable。MSN、Finviz、TradingView、PortfoliosLab 页面只作补充阅读，不覆盖脚本数值。不编造任何数字。

4. 继续按 setup/daily.md 生成原有九标的日报。在 catalyst-calendar 核查未来 7 天已确认的重要事件；有新财报再调用 earnings-analysis。每条结论附公告日期和原文链接。

5. 报告写入 reports/sessions/<新加坡日期>-AM.md，先英文后中文、各不超过一页，结构：
   - Market Snapshot / 市场快照（标普 1D/5D/3M/1Y、VIX、恐慌贪婪、HYG、JNK、HY 利差、10Y、DXY、SPY 对 RSP、IWM、板块广度，每项写数据日期，取不到写 Data unavailable）
   - Scenario Review / 场景复盘（昨晚封存 vs 收盘后重算，到期打分结果）
   - Range Scorecard / 区间打分（今日到期条目：是否覆盖、宽度、止损是否触发及之后走势）
   - QQQ 新区间、支撑压力、止损与分批参考（注明“统计参考，不是买卖建议”）
   - Risks / Opportunities / 1–2 周展望（各 2–3 条）

6. 只提交 state/、reports/ 和 daily.py 追加的 history/ 变动，推送回 claude/research-daily，冲突时重新拉取，不强推。

最后告诉我：早报路径、远端提交号、亚洲封存数、美股已评分数（场景/区间/一日预测分开）、当前场景、哪些数据源取不到。报告末尾注明实际调用的 Skill；未调用注明“无触发事件”或“云端未加载”。
```

---

## PM 晚报（18:00 SGT）：美股盘前场景与区间预测 + 亚洲当日收盘打分

```
执行 PM 晚报。使用 helloketty1028/market-research-project 远端 claude/research-daily 分支的最新提交，并作为输出分支。读取 CLAUDE.md、setup/session-cycle.md 的 PM 流程和 setup/macro.md。

1. 美股盘前封存（先做，在美股开盘 09:30 ET 之前推送）：
   a. 确认今晚是否为美股交易日（history/US-QQQ/sessions.csv），休市则跳过本步。
   b. 运行 python scripts/macro.py fetch --out state/macro/<新加坡日期>-PM.json。恐慌贪婪指数取不到时，用 web fetch 打开 https://edition.cnn.com/markets/fear-and-greed，能读到才写进快照 manual.FNG（含 score、rating、as_of、url）。估值偏高能找到可靠来源时写 manual.valuation_stretched 并附链接，否则不写。
   c. 运行 python scripts/macro.py seal --snapshot state/macro/<新加坡日期>-PM.json --session <今晚美股交易日>，封存五档场景判断。
   d. 按 session-cycle.md 封存 QQQ 的 oc-sign-v1 一日预测。
   e. 推送并确认远端提交。首份封存不可覆盖。

2. 亚洲当日收盘打分：
   a. 按 session-cycle.md 给今天早上封存的亚洲一日预测评分。
   b. 运行 python scripts/ranges.py score --markets HK,SG,CN，给今天到期的亚洲区间打分。
   c. 运行 python scripts/ranges.py issue --markets HK,SG,CN，以今天收盘为起点封存亚洲新区间（行情滞后的标的记“待补”，下次补发）。
   d. 没命中的条目按 setup/macro.md 的四类原因归因，附证据。

3. 每周最后一个 PM（通常周五）：
   a. 为每只启用标的核查基本面、事件（未来 30 天财报、解禁、除权、指数调整、监管）和舆情（新闻情绪、评级、内部人交易），写 notes.json，运行 python scripts/ranges.py card --id <id> --input notes.json，生成风险评分卡。
   b. 运行 python scripts/macro.py stats 和 python scripts/ranges.py stats，写周报 reports/sessions/<新加坡日期>-weekly.md：区间覆盖率和宽度、止损有效率、各档位后续回撤、场景延续率和操作规则命中率、偏差归因、改进建议。规则是否修改由用户决定，不自动改。

4. 报告写入 reports/sessions/<新加坡日期>-PM.md，先英文后中文、各不超过一页：
   - Market Snapshot / 市场快照（同 AM，写数据日期）
   - Scenario Assessment / 场景判断：Scenario N — 名称，triggered 还是 best_fit，满足和缺失的标准，系统性风险（风萧萧）信号逐条列出
   - Recommended Action / 操作规则：按场景对应的加仓、减仓、分批规则，注明“规则参考，不是个性化投资建议”
   - 亚洲打分结果与新区间、支撑压力、止损
   - Risks / Opportunities / 1–2 周展望

5. 遇到财报或未来 7 天已确认的重要事件，调用 Equity Research 的财报分析或事件日历 Skill；个股有重大业绩变化且同行数据可核实时，再调用 Financial Analysis 的可比公司估值 Skill。新增发现附原始来源和发布时间。

6. 只提交 state/ 和 reports/，推送回 claude/research-daily，冲突时重新拉取，不强推。

最后告诉我：晚报路径、远端提交号、今晚场景判断、已封存数、亚洲已评分数、哪些数据源取不到。报告末尾列出实际调用的 Skill；未调用注明“无触发事件”或“云端未加载”。
```
