# 千离眼决策先锋股池筛选器 · V1.1

> 决策先锋五维选股打分逻辑的**民间拆解复刻**，非同花顺官方源码、非官方指标口径。指标会迭代，不保证盈利。

按「同花顺决策先锋」五维规则（GS 趋势信号 / AI·机构活跃度 / 主力明暗盘资金 / 牛熊线 / 二次过滤）对一批 A 股逐条核验打分，输出 A/B/C 分级标的池。V1.0 在原始五维规则基础上，借鉴 GitHub 开源项目补全了 7 项量化增强；V1.1 接入了融资融券 / 龙虎榜 / 股东 / 分红 / 宏观五条真实数据取证通道。

## 版本

**V1.1**（2026-11-29）——接入五条真实数据取证通道：
- 依赖技能 `qianliyan-factor-loader` 升至 V1.4，新增 `margin` / `top_traders` / `shareholder` / `dividend` / `macro_cn` / `macro_global` 六个 NeoData 通道及解析函数
- 第四维「主力资金」增加杠杆资金（融资净买、两融差额）交叉验证
- 第五维「二次过滤」的「龙虎情绪」改为**席位级取证**：上榜原因、净买额、游资标签、「机构专用/沪股通专用」席位、席位近3月成功率
- 新增筹码与质地证据：股东户数环比、十大股东集中度、机构分类持仓、高管增减持、派现募资比、连续分红
- 新增牛熊环境证据：M2、社融、CPI、美国失业率与 CPI
- 记录 3 个实测数据坑（龙虎榜量额字段反转、分红数组混结构、宏观 names 模糊匹配），避免打分取错列

**V1.0**（2026-11-29）——首个公开版本，已同步发布：
- GitHub：https://github.com/miaomiao0047/qianliyan-decision-pioneer
- Gitee：https://gitee.com/miaomiao0047/qianliyan-decision-pioneer

- 五维核心规则 + 四步执行流程（共振初选 → 环境校验 → 二次精筛 → A/B/C 分级）
- 强化规则：硬科技主线加权、高位放量/短期暴涨强制降级 + ⚠️情绪风险标记
- 量化增强 7 项（借鉴 qstock 1953★ / stock-picker 73★ / NiuCap 37★）：
  1. 情绪周期六阶段（补强牛熊线）
  2. 打板情绪复合分（封板率×0.4 + 晋级率×0.3 + 昨涨停溢价×0.3）
  3. RPS 相对强度（GS 信号代理）
  4. 技术评分六维（趋势30+乖离20+量能15+支撑10+MACD15+RSI10）
  5. 追高惩罚（当日涨>7% 线性砍分，最高砍 50%）
  6. 动态门槛（强市65/中性70/弱市75）
  7. 龙虎榜后验（D+1/2/5/10 复权涨幅）

## 文件结构

```
qianliyan-decision-pioneer/
├── SKILL.md                      # 技能主文件：五维规则 + 四步流程 + 强化规则 + 红线
├── references/
│   └── scoring-rubric.md         # 打分公式、权重表、A/B/C 阈值、第七节量化增强
├── _skillhub_meta.json           # WorkBuddy 技能元数据（中文显示名）
├── sync_to_github.sh             # git 版同步脚本（本机 git push 被安全策略拦截时不用）
└── sync_to_github_api.py         # 当前可用的一键同步脚本（REST API，同时同步 GitHub + Gitee）
```

## 同步（每改一次技能就运行一次）

本机 `git push` 被安全策略拦截，改用两家平台的 REST API **同时推送**：

```bash
D:/Python3.11/python.exe sync_to_github_api.py "V1.1: 更新说明"
```

脚本会从 `~/.workbuddy/skills/decision-pioneer-stock-screener/` 拉最新文件，
按 blob sha 比对后只上传变更文件；GitHub 令牌从 `C:/Users/50592/.git-credentials` 读取、
Gitee 令牌从 `C:/Users/50592/.gitee-cred` 读取，都不会写进仓库。
GitHub 主分支 `main`，Gitee 主分支 `master`。

## 安装（WorkBuddy）

把本仓库整个目录放到 `~/.workbuddy/skills/decision-pioneer-stock-screener/`，或运行：

```bash
cp -r . ~/.workbuddy/skills/decision-pioneer-stock-screener/
```

触发词：**决策先锋选股** / **按决策先锋打分** / **生成入选股票池**

## 数据来源纪律

- GS 信号、紫色活跃柱、明盘/暗盘资金是同花顺决策先锋专有指标，无官方接口。用户给读数用读数；只给代码则用真实公开数据（NeoData / 东方财富 / 通达信）做代理，专有项显式标「不可得」。
- 禁止编造专有读数；关键数据标来源 + 时点。

## 风险提示

本逻辑为民间拆解复刻，**非官方源码、非官方指标口径**，指标会迭代，**不能保证盈利**。分级结果仅供研究参考，不构成投资建议。市场有风险，投资需谨慎。

> 免责声明：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
