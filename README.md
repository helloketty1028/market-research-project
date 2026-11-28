# 四市场盘后研究初始化包
## 第一次使用
1. Windows 安装 Python 3.11 或 3.12 和 Git，将 ZIP 解压到自己的项目目录。找到与 CLAUDE.md 同级的文件夹，在 PowerShell 中切换到该目录。执行 py -3 scripts/daily.py --check。首次应显示 US-NVDA 和 US-QQQ。
2. 用 Claude Desktop 的 Code → 本地项目选择此目录，或在此目录执行 claude。选择个人 Pro 账号。确认本次对话可以使用 Alpha Vantage。输入“读取 CLAUDE.md，按 setup/daily.md 在本地跑一次，使用真实行情，不推送 Git”。Windows 若无 python 命令使用 py -3。基础采集程序仅使用 Python 标准库。
3. 打开 reports/ 下以新加坡日期命名的 Markdown 文件，并检查 state/US-NVDA/ 的行情 JSON。重复一次运行，确认同一标的及交易日只有一条行情。建议在新加坡早上 07:30 以后执行。此模板统一排除新加坡当天交易日期，供次晨使用。
## 启用 Claude 云端定时任务
1. 在 GitHub Desktop 将这个文件夹创建为仓库或添加已有仓库；首次提交代码后 Publish repository，保留私有。也可在本目录用 git init -b main、git add .、git commit -m "Initialize market research"，然后用 GitHub Desktop 添加并发布已有仓库。
2. 从默认分支创建 claude/research-daily 并发布此分支。该分支保留运行代码和累计数据；之后如在 main 修改程序，先把相应更新合入运行分支。
3. 打开 https://claude.ai/code/routines ，New task。选择刚发布的私有仓库、Cloud environment、Schedule → Daily、07:30 Asia/Singapore，连接器勾选 Alpha Vantage。普通 UTC cron 为 30 23 * * *。若有 CRON_TZ 前缀则保留时区并填当地时间。通过已授权的 MCP 调用无需向 Claude 粘贴密钥。基础采集无需 pip install。
4. 提示词：“使用远端 claude/research-daily 的最新提交，同时将其作为输出分支。读取 CLAUDE.md 和 setup/daily.md 并执行。仅推送 state/ 和 reports/ 的变化到此分支。告诉我行情截止日期、成功和失败项、报告路径和远端提交号。”
5. 点 Run now。去 GitHub 切到 claude/research-daily 查看日报。再运行一次，验收同日无重复行情。若云端没有授权，先连接 GitHub 并给本任务添加 Alpha Vantage。在 History 展开运行记录，核对任务内的取数以及 git push，不只看外层状态。
## 扩展
config/watchlist.csv 里的 SG/HK/CN 均为待验证样例。逐市场核实本账户行情权限和供应商使用的代码、币种、日历、日期，再修改 source、symbol 和 enabled；给 setup/daily.md 补上对应数据接口与字段映射。普通基金须另指定份额和净值披露口径。股票/ETF 的概率模型接入见 setup/model.md。港股、新加坡标的的备用行情源写在 watchlist 的 fallback_sources 列（格式 来源名=代码，多个用分号隔开）；history_symbol 用于连接器标的（如 QQQ）从 Yahoo 取历史日线，报价仍走原来源。
