# OKX V5 接口核对记录

> 核对时间：2026-10-15。目的：交易链路（L3）上模拟盘实测前，把代码依赖的接口细节逐项核对。
> 官方文档站 `www.okx.com/docs-v5` 是前端渲染页面，直接抓取只能拿到目录，因此本核对以
> **官方 Python SDK 源码（github.com/okxapi/python-okx）**、**CCXT 实现** 和社区转载的官方参数表为主要依据。
> 标「待实测」的项将在模拟盘逐项验证。

## 已确认（高置信）

| 项 | 结论 |
|---|---|
| 模拟盘 | 同一 REST base（https://www.okx.com）+ 请求头 `x-simulated-trading: 1`；模拟盘 Key 不过期 |
| K线 | `bar` 支持 1m~3M（4H 有效）；`candles` 上限 **300**、`history-candles` 上限 **100**；`after=ts` 返回**更早**的数据（倒推历史用），`after`/`before` 不能同传 |
| 限速（每 IP） | candles **40 次/2s**、history-candles 20 次/2s、tickers 20 次/2s、instruments 20 次/2s；超限报 `50011`。本程序 0.15s 间隔（≈13 次/2s）安全 |
| `attachAlgoOrds` | 是下单正式参数；子字段：`attachAlgoClOrdId` / `slTriggerPx` / `slOrdPx` / `slTriggerPxType` / `tpTriggerPx` / `tpOrdPx` / `tpTriggerPxType` / `cxlOnClosePos` / `reduceOnly`；`*OrdPx = "-1"` 表示触发后市价执行；`*TriggerPxType` ∈ last/index/mark（默认 last） |
| 重复 clOrdId | 原订单**保持有效**，不会重复成交；重试应查单视为成功 |
| close-position | 请求字段 `instId/mgnMode/posSide/ccy/autoCxl/clOrdId`；`autoCxl=true` 平仓时自动撤销挂单；net 模式无需 posSide |
| 查单 | `GET /trade/order` 用 instId+clOrdId；`state` ∈ live/partially_filled/filled/canceled；**查单响应没有 sCode/sMsg，用 state 判断** |
| set-leverage | net 模式**不传** posSide；双向模式必传 long/short |
| account/config | `posMode` ∈ net_mode / long_short_mode；`acctLv` 1~4 |
| account/positions | net 模式 `posSide="net"`，**pos>0 为多、pos<0 为空**；关键字段 avgPx/lever/liqPx/upl/mgnMode/markPx |
| 错误码 | `51008` 余额/保证金不足；`50015` TP/SL 参数只给一半；`51020` 小于最小下单量；`50011` 限频；`51011/51016` 订单号重复 |

## 模拟盘实测结论（2026-10-15，l3check 最终 12/12 通过）

1. ✅ **`attachAlgoOrds` 用于 SWAP 市价单：被接受**（无需降级；止损单出现在算法挂单列表，
   读回的 slTriggerPx 与提交值一致）。降级路径（`_place_standalone_sl`）保留作为保险，
   且其 `ordType=conditional` 独立止损单同样实测可用
2. ✅ 重复 clOrdId：改用哈希后未再触发重复；查单补偿逻辑就绪（真实重复码仍未观测到，低优先级）
3. ✅ 模拟盘能力：行情/账户/下单/查单/算法挂单查询/撤销/平仓/对账全部可用；
   唯一门槛是 acctLv=1（简单交易模式）不能下合约单 → 需切「单币种保证金模式」

## 代码调整记录（2026-10-15）

- `okx_client.close_position`：请求体增加 `autoCxl: True`（平仓自动撤挂单）
- `trader.open_position`：attachAlgoOrds 被拒时自动降级重试 + 补挂独立止损单；失败则明确记录"无保护持仓"告警
- `trader._handle_place_error`：重复订单判定兼容 51011/51016
- `backtest.fetch_symbol_bars`：分页保持 `after=最旧ts` + ts 去重（对 after 语义的两种解释都安全）
- 限速：维持全局 0.15s 最小间隔（低于所有相关端点限速的一半）

## 模拟盘实测发现（2026-10-15，src/l3check 运行记录）

| 发现 | 细节 | 处理 |
|---|---|---|
| clOrdId 格式约束 | ≤32 字符且**仅限字母数字**；带连字符/超长报 `51000 Parameter clOrdId error` | 已改为 16 位字母数字哈希（`trader._cl_ord_id`，确定性哈希保证幂等） |
| 账户模式门槛 | 模拟盘默认 `acctLv=1`（简单交易模式）**不支持合约 API 下单**：`51010 You can't complete this request under your current account mode` | 需在 OKX 网站/App 将账户模式切换为「单币种保证金模式」；API 无法代切（`51070`：必须在网站/App 操作） |
| 切换账户模式副作用 | 切换后持仓模式变为 `long_short_mode`（双向持仓） | 代码自动适配（下单/平仓按方向传 posSide=long/short），实测通过 |
| 算法挂单查询 | `GET /trade/orders-algo-pending` 的 **ordType 为必填**（缺失报 `51000 Parameter ordType error`） | 已加 ordType 参数（conditional/oco/trigger 逐一查询） |
| 止损触发价规则 | 多单止损触发价**必须低于**参考价：`51304 SL trigger price cannot be higher than the mark price`（mark 类型）/ `51280 SL trigger price must be less than the last price`（last 类型） | 实盘用 mark（默认，防插针）；挂极近止损时需按最新价重取并留足深度 |
| 全仓模式验证 | `td_mode=cross` + `long_short_mode` 全链路 **12/12 通过**（set-leverage 带 posSide、下单、平仓、止损触发、对账均正常） | ✅ 用户习惯全仓，已切换并实测 |
| 原生止损全链路 | 独立止损单触发后**交易所自动市价平仓**，随后 `reconcile()` 正确清理本地记录 | ✅ 实测通过（触发→平仓→对账闭环） |
| 平仓撤挂单 | `close-position` 带 `autoCxl=true` 时，附带的附带止损单被自动撤销（列表归零） | ✅ 实测通过 |
| 账户接口 | `get_account_config`/`get_balance` 正常（demo 余额 5000 USDT） | ✅ |
| 错误信息链路 | 顶层 code=1 + `data[0].sCode/sMsg` 能正确解析并展示（51000/51010/51304 均完整捕获） | ✅ 错误处理符合预期 |

> 实测期间修复的程序 bug：clOrdId 格式（51000）、降级逻辑定义缺失（NameError）、
> 算法挂单查询缺 ordType、reduceOnly 与 posSide 的适用场景区分（双向持仓模式用 posSide）、
> **止盈价越界**（2026-10-15 实盘运行发现：ZAMA ATR% 74% 时 2R 止盈价算成负数 →
> `51000 Parameter tpTriggerPx error` 整单被拒 → 已加 `max_atr_pct` 波动过滤 + 止损/止盈越界保护）。
> 该次拒单为原子拒绝：**未产生任何持仓与损失**。

## 参考来源

- 官方 Python SDK 源码：github.com/okxapi/python-okx（Trade.py / Account.py / MarketData.py / PublicData.py）
- CCXT okx.py（错误码映射、限速 cost）
- 官方文档 Overview 段（模拟盘 header、错误码 50011）+ 社区转载的官方参数表（CSDN 等，中等置信）
