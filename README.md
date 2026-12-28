# 拟人分段（astrbot_plugin_smart_segment）

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16%2C%3C5-4f7cff)](https://github.com/AstrBotDevs/AstrBot)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.5.0-blue)](CHANGELOG.md)

用「**硬边界骨架永不合并 + 方案选择题贝叶斯边际软切**」引擎替代 AstrBot 内置的单条正则分段：
完整句子和换行永远不会被强行缝在一起；普通句内的逗号、分号经判断模型选方案，过半方案赞成才下刀；绝不按字数凑段长硬切，也不按条数配额压段。

## 为什么

AstrBot 内置分段靠一条正则切句末标点：英文句点 `I think we should go. But not now.` 切不开，加上英文句点又会误伤小数 `0.5`、版本号 `v1.2.3`、URL、颜文字和代码。

而纯字数凑段长的拟人分段（例如固定压成 3 条、`0.4×总长` 凑段长）又会把好几个完整句子缝成一段话。V8 把两件事彻底分开：
- **发几条、每条在哪断** → 由硬边界（句号、问号、叹号、省略号、波浪号、换行、列表项）决定骨架，永不合并；
- **一句话内部要不要再拆成两条短气泡** → 只在该句内部的 `，` `；` 上，由 Jev 判断模型用方案选择题决定。

## 怎么做的（V8，0.5.0 起）

```
① protect()   受保护片段遮蔽
   代码块 / 行内代码 / URL / Markdown 链接 / 括号与引号
   / 英文称谓与昵称（Dr. Miss.桃 A.R.O.N.A）/ 列表编号
   / 数字区间（1~3、v1~v2）/ 时间与比例（12:30、3：1）/ &&…&& 表情标记

② 硬边界定骨架（各单元永不合并）
   · 句末标点 。！？!? 与英文句点
   · 省略号 … / …… / ...（连续 … 整体识别绝不中间劈断；停顿含义强，如「呃……」独立成泡不合并）
   · 波浪号 ~ / ～（硬句末；但若 ~ 前不足 5 字如「好耶~我们出发吧」允许与下文连发）
   · 换行、列表项 / 标题 / 表格行 / 代码块（列表项内「标题+链接+正文」保留为一整条，内部不软切）

③ 软切准入（仅普通句内，顿号「、」与冒号「：」永不切）
   · 方案选择题：给每个句单元列出几种切法（含「不拆」）让判断模型选，一次请求判完所有句单元
   · 贝叶斯边际支持率 mA：支持在某处下刀的所有方案概率加总，mA >= 0.50（默认）才切
   · 单句内部最多软切 2 刀（默认），防止一句话被剁太碎
   · 降级铁律：Jev 关闭 / 超时（默认 2500ms）/ 异常时只按硬边界切，绝不用 18/45 字阈值乱切软标点

④ 出站标点
   软切处吃掉末尾的 `，` / `；`；句末标点原样交给 AstrBot 内置 `content_cleanup_rule`：
   默认 `"。\s*$"` 会清掉每泡末尾的 `。`（符合真人气泡末尾少带句号的习惯），`~`、`…`、`！`、`？` 保留。
```

更详细的架构演进复盘、语料重算与校准数据见 [docs/DESIGN.md](docs/DESIGN.md)。

## 安装

把本目录放进 `AstrBot/data/plugins/`，重启或重载插件即可。

### 必须配合的配置修改

内置分段逻辑**仍然要开着**——它负责逐段发送（间隔默认由本插件的拟人打字引擎接管，见下文「拟人打字发送间隔」；关闭插件的 `typing_interval_enabled` 时才退回内置 `interval_method` 计算）。
但它的正则必须改成**直通式**，否则会对本插件已经切好的段再切一遍：

```json
"platform_settings": {
  "segmented_reply": {
    "enable": true,
    "regex": "(?s).+",
    "content_cleanup_rule": "。\\s*$",
    "only_llm_result": true,
    "split_mode": "regex",
    "words_count_threshold": 150
  }
}
```

`(?s).+` 匹配整段文本 → 内置逻辑认为"只有一段"→ 不会二次切分，但仍会逐组件发送并计算间隔。

> `content_cleanup_rule` 会去掉每段末尾的句号，这是内置行为，可与本插件共存。
> 若想保留句号，把它置空（`""`）。
>
> 注意：内置分段在 `words_count_threshold`（默认 150）以上不分段。本插件长消息可能
> 产出 80–120 字的段，仍在 150 以下，不受影响；若产出超过 150 字的段（长句无标点等），
> 内置逻辑会跳过它并原样发送，这也是想要的效果。

插件启动时会检查这一项，不是直通式就写一条警告日志。

## 配置项

### 分段与软切

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enable` | true | 总开关 |
| `structured_enabled` | true | 启用列表/标题/表格/代码块结构单元（内部不软切、不跨项合并） |
| `tilde_merge_min_chars` | 5 | `~` 前正文小于该字数时允许与同行下文合并（0 = `~` 一律硬断；省略号不受此项影响，永不合并） |
| `enable_in_groups` / `enable_in_private` | true | 群聊 / 私聊启用 |
| `skip_if_over_chars` | 0 | 超过多少字时不分段（0 = 不限制） |
| `warn_on_builtin_regex` | true | 内置正则未直通时写警告日志 |
| `debug_log` | false | 输出分段结果与 Jev 边际支持率调试日志 |
| `jev_break_enabled` | true | 启用 Jev 方案选择题软切（关闭则只切硬边界） |
| `decision_provider_id` | 空 | AstrBot「提供商 → 判断模型」中的 `systemone` Provider ID（如 `moark_decision`）；留空用当前默认判断模型 |
| `soft_cut_marginal_threshold` | 0.50 | 软切边际支持率阈值：过半方案赞成才切。调低到 0.40 更积极（闲聊更碎，长汇报也会切更多刀）；调高到 0.55~0.60 更稳 |
| `max_cuts_per_unit` | 2 | 每个硬句单元内部最多软切刀数（只限软切刀数，绝不合并硬句/换行；0 = 不做软切） |
| `max_plan_candidates_total` | 48 | 单次请求最大软候选数（超出时按硬句轮询均摊名额） |
| `jev_min_len` | 6 | Jev 打分触发最小字数（不设上限，长回复一样送评） |
| `jev_break_timeout_ms` | 2500 | Jev 请求超时毫秒数，超时只按硬边界发送 |

> 0.5.0 已移除 V6/V7 旧参数：`adaptive_target_ratio`、`target_min_len`、`target_max_len`、`max_len_ratio`、`sentence_flush_ratio`、`max_segments`、`max_segments_structured`、`jev_mode`、`jev_break_threshold`、`jev_veto_threshold`、`jev_piece_len`、`jev_break_url`、`jev_break_model`、`jev_break_api_key`。旧配置文件中残留的同名键会被自动忽略。
> 若使用 AstrBot 4.30.5 自带 `context.decision.ask` 的插件需要注意：其官方 `SystemOneDecisionProvider` 校验 `choice` 题型时强制要求 Moark 不返回的 `confidence` 字段，会导致报错；本插件 V8 内置了复用 provider 连接池的容错 HTTP 客户端，不受影响。

### 打字节奏与主动消息

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `typing_interval_enabled` | true | 启用拟人打字发送间隔（替代内置 `log` 间隔，详见下节） |
| `typing_speed_profile` | `relaxed` | 打字档位：`relaxed` 松弛摸鱼 / `standard` 标准拟人 / `focused` 专注打字 |
| `typing_custom_cpm` | 0 | 自定义基础打字速度（汉字/分钟，0 = 用档位默认） |
| `typing_first_delay_min` / `typing_first_delay_max` | 0.2 / 0.8 | 第 1 条气泡发送前微顿范围（秒） |
| `typing_habitat_sync` | true | 联动 `inner_habitat` 昼夜节律调速（仅读事件标记，零模型调用） |
| `typing_image_range` / `typing_face_range` | `2.5,4.8` / `0.8,1.6` | 非首条为图片表情包 / QQ 小表情时的间隔范围（秒） |
| `typing_voice_range` / `typing_other_range` | `0.5,1.2` / `2.0,4.0` | 非首条为语音 / 其他组件（视频文件等）时的间隔范围（秒） |
| `typing_max_interval` | 0 | 单段间隔硬上限秒数（0 = 档位默认：22 / 18 / 15 秒） |
| `typing_debug_log` | false | 输出每段实际间隔与节律倍率日志 |
| `typing_input_status_link_enabled` | true | 私聊打字间隔期间发送「对方正在输入…」状态（联动 better_qq_chat） |
| `proactive_segment_enabled` | true | 启用主动消息分段（覆盖定时任务 / `send_message_to_user` / `context.send_message`） |
| `proactive_min_chars` | 25 | 主动消息纯文本切分最小字数（低于此值或纯图原样即发） |
| `proactive_split_with_image` | true | 带图主动消息：文字切分按节奏发、图片作为最后一条发出 |
| `proactive_enable_in_groups` / `proactive_enable_in_private` | true / true | 主动消息分段在群聊 / 私聊的独立开关 |
| `proactive_interrupt_mode` | `smart` | 插话处理：`smart` 私聊停发+临时备注给模型、群里 @Bot 合并收口 / `off` 不打断 |
| `proactive_pace_tool_chain` | true | 20 秒内连续主动工具纯文本调用之间补打字衔接间隔 |

## 拟人打字发送间隔（0.3.0 起）

内置分段的 `interval_method=log` 是按对数增长：`log(字数+1, 2.8)`，9 字只给约 2.5 秒、90 字也只给约 4.6 秒，且第 1 条气泡前也要睡一遍，容易有「机关枪式连发」的 AI 感。

本插件默认接管**内置分段逐组件发送时的间隔计算**（仍保留内置的逐段发送、`Reply`/`At` 引用头合并、语音单独发、`after_message_sent` 钩子和停止保护，**不修改任何 AstrBot 核心文件**）：

- **仅在内置分段开启且判定需要分段时生效**（因此 AstrBot 内置 `segmented_reply.enable=true` 且 `regex=(?s).+` 直通需保持不变）；
- **第 1 条微顿即发**：默认只睡 `0.2~0.8s`（LLM 生成整段回复的时间已经相当于真人的思考时间）；
- **后续文本气泡线性打字模型**：
  `T = T_think + L_eff / v_type + T_tail`
  - `T_think`：每条构思/敲击准备的三角分布底盘，以及少量（6%~10%）走神长尾停顿；
  - `L_eff`：等效字数（中文 1.0、英文数字 0.45、标点 0.55、表情 1.0），超过 25 字部分乘连贯打字折扣系数；
  - `v_type`：按档位抽样的打字速度（字/秒），模型生成时长越长也不会让分段彼此越挨越紧；
  - 超 25 字长段封顶保护，避免让人干等过久。

### 三档预设实测均值

| 档位 | 基础速度 | 9 字气泡均值 | 25 字气泡均值 | 40 字气泡均值 | 体感 |
| --- | --- | --- | --- | --- | --- |
| `relaxed`（默认，松弛摸鱼） | 188 字/分 | ~6.4s | ~11.5s | ~15.4s | 贴近本群真人多气泡连发实测 |
| `standard`（标准拟人） | 275 字/分 | ~4.1s | ~7.7s | ~10.6s | 专注聊天、不墨迹 |
| `focused`（专注打字） | 330 字/分 | ~3.2s | ~6.3s | ~8.7s | 手速快、任务问答 |

> 说明：本机 LivingArchive 21,082 段真人连续发言串中，6–10 字相邻气泡中位数为 7.75s（含看手机分心的长尾），本插件 `relaxed` 默认把典型值放在 6~7s 一档，兼顾像真人与不拖沓；想完全复刻实测中位区间可用 `typing_custom_cpm` 调到 170~180。

### `inner_habitat` 作息联动（默认开启）

当 `typing_habitat_sync=true` 时，直接读取 `inner_habitat` 写入事件 `extra` 的 `_habitat_biorhythm_phase` 和 `_habitat_is_emergency_or_task`（**不读数据库、不额外调模型**）：

| 节律阶段 / 条件 | 速度倍率（>1 更快，<1 更慢） |
| --- | --- |
| `deep_sleep` 深睡被叫醒 | ×0.76 |
| `wind_down` 睡前困倦 | ×0.84 |
| `dark_phase_rest` 夜间低电量 | ×0.86 |
| `wake_inertia` 刚醒迷糊 | ×0.88 |
| `afternoon_dip` 午后犯困 | ×0.92 |
| `morning_clear` 晨间清醒 | ×1.08 |
| `evening_bright` 晚间活跃 | ×1.05 |
| 紧急 / 任务回合（优先于困倦） | ×1.28 |

### 关闭与回退

把插件配置 `typing_interval_enabled` 设为 `false`（或停用/卸载本插件）会立即还原 AstrBot 内置 `_calc_comp_interval`；届时逐段间隔退回 WebUI 内置分段的 `interval_method` 与 `interval` / `log_base` 设置。多会话并发时各回复的气泡序号由 `ContextVar` 隔离，不会互相串台。

## 主动消息分段：定时任务与工具发送（0.4.0 起）

### 为什么普通分段管不到定时任务？

AstrBot 的 Agent 定时任务（Cron）在唤醒模型时把 `emit_output` 设为 `False`，并在提示词里要求模型**只能用 `send_message_to_user` 工具发消息**；而 `send_message_to_user` 和插件直接调用的 `context.send_message` 都会直达 `platform.send_by_session`，不经过 `on_decorating_result` 和 `RespondStage`。因此定时提醒、跨会话工具发送、`inner_habitat` 自主分享等经常以一整条长文发出。

### 0.4.0 如何解决

插件在 `Context.send_message` 出口做了一层**只针对主动消息**的包装（普通聊天回复走 `event.send` 不经过这里，和上面的「拟人分段 + 打字间隔」互不重叠）：

1. **准入规则（防误伤）**：
   - 纯文本 ≥ `proactive_min_chars`（默认 **25 字**）才切分；短提醒（如“该喝水啦”）与纯图直接原样即发；
   - 含语音、文件、视频、合并转发、卡片等组件的链**始终整链原样直发**，绝不拆乱；
   - 带图消息默认开启 `proactive_split_with_image`：文字按聊天同款分段引擎切分并走打字节奏发出，**图片作为最后一条紧跟发出**。
2. **打字节奏**：完全复用 `TypingPacer`（首条 `0.2~0.8s` 微顿、松弛/标准/专注三档、`inner_habitat` 作息联动、上限保护）。
3. **插话与未发内容的处理**（`proactive_interrupt_mode: smart`）：

| 场景 | 剩余未发内容的处理 | 模型侧如何知道 |
| --- | --- | --- |
| **私聊收到用户新消息**（会触发新 LLM 回合） | 立即停发剩余文字段与未发配图（不把旧内容硬倒出来） | 通过 `mark_as_temp()` 临时 `<system_note>` 挂在下一次 `on_llm_request`（不进持久历史），注明哪几段/哪张图未发出；模型回复后自动清除。用户追问可自然续讲，转移话题也不突兀 |
| **群聊普通群友未 @ 的闲聊**（不触发 Bot 唤醒） | 不打断，按打字节奏把当前短串发完 | 内容完整送达，无需备注 |
| **群聊有人 @Bot 或引用回复 Bot** | 剩余文字合并成 **1 条消息立即收口发完**（不丢信息、不再慢刷屏） | 内容已真实全部发出，无需备注 |

4. **连续多次工具调用**：20 秒内对同一会话的第 2 次及以上主动纯文本发送会自动补一个打字衔接间隔，避免模型连调工具时“秒发连击”。
5. 关闭 `proactive_segment_enabled` 或将 `proactive_interrupt_mode` 设为 `off` 可单独关闭对应能力；卸载插件会 100% 还原 `Context.send_message`。

## Jev 语义辅助（0.2.2 起走 AstrBot 判断模型）

插件不再读取或依赖任何其它插件的配置：开启 `jev_break_enabled` 后直接调用 AstrBot
4.30 内置的 `context.decision`（支持 `system_one_decision` / `openai_decision`）：

1. **聊天软边界打分**（`jev_mode = "smart"`）：对含 ≥2 个 `，；：` 的普通单行聊天（20–160 字），
   在受保护片段之外的软停顿处一次性批量提问。高分边界（≥82%）提前断成气泡；低分强关联
   （≤35%，如「如果…就…」「虽然…但是…」「刚看了下，好像…」）不主动在此切断，等后续更自然处再断。
2. **过长无标点段安全切分**：规则切完后若有 ≥36 字（不含 URL）的纯文本段，先用 `protect()` 遮蔽
   URL/代码/引号/括号/时间/缩写，仅在安全语气词/连词处生成候选断点，一次请求可切多刀；
   结构化列表回复跳过此步，防止把分点拆散。
3. **超时与容错**：超过 `jev_break_timeout_ms` 或未配置判断模型时静默回退纯规则；内置结果缓存。

## 调试命令

```
/分段测试 我仔细看了看，这只白发黄瞳的小人我也认不出是谁。拿不准就不瞎猜啦。
```

仅管理员可用。会显示原文长度、段数、每段字数与内容；当分段数 >1 且拟人打字间隔开启时，还会附上每段的平均间隔估值与当前档位。

## 边界用例与校准效果（V8）

> 纯硬边界列表示 `soft_scores=None`（Jev 未开启或超时降级）时的确定性结果；开启 Jev 方案题后，句内 `，` `；` 在贝叶斯边际支持率 `mA >= 0.50` 时追加软切。

| 用例 | 纯硬边界结果 | 开启 Jev 方案题后的校准实测表现 |
| --- | --- | --- |
| `I think we should go. But not now.` | 2 泡（英文句点正确切分） | 同左 |
| `Dr. Smith said it's fine. Don't worry.` | 2 泡（`Dr.` 受保护不切） | 同左 |
| `版本 v1.2.3 修好了。耗时 0.5 秒。` | 2 泡（版本号/小数不误切） | 同左 |
| `他说"怎么了？有事吗？"然后走了。` | 1 泡（引号内 `？` 受保护） | 同左 |
| `速度大概在 1~3 tok/s，大概 ~22:56 能跑完` | 1 泡（区间与时间前的 `~` 保护不切） | 同左 |
| `今天玩得超开心~明天接着一起玩` | 2 泡（`~` 硬句末断） | 同左 |
| `好耶~我们出发吧` | 1 泡（`~` 前 2 字 <5，宽容合并） | 同左 |
| `呃……让我想想` | 2 泡：`呃……` / `让我想想`（省略号整体不劈断、不合并） | 同左（省略号属硬边界） |
| `才不是我呢！眼睛、发卡都不对……鱼是鱼，我是我！` | 3 泡（`！` 与 `……` 均为硬句末） | 同左 |
| `1.先做A\n2.再做B\n3.最后做C` | 3 泡（列表项各自完整） | 同左（列表项内部不软切） |
| 7 个完整短句共 56 字（`第一句话很短。第二句话也很短。…`） | **7 泡**（绝不因段数上限合并句号） | 最多在单句内部下软刀，绝不跨句号合并 |
| `今天去超市买了好多东西，累死了，你呢` | 1 泡（未过软切阈值） | 实测 Jev 倾向切成 2 泡（如 `今天去超市买了好多东西，累死了` / `你呢`） |
| `搭着用最顺手呀。grep 认死字面，查准符号和报错又快又稳，只是换个说法就瞎；向量能按意思先摸到大概位置，可代码一改索引容易旧，抠精确名字也不如它靠谱。` | 2 泡（按句号分两段） | **3 泡**：`搭着用最顺手呀` / `grep…只是换个说法就瞎` / `向量能按意思…抠精确名字也不如它靠谱`（与期望完全一致） |
| `因为官方已经发了正式公告，所以这次就不用来回猜了` | 1 泡 | 1 泡（从句护栏 + 方案题否决，0 误切） |
| `通篇拿事故和伤亡编段子，福建“二杀三杀”那是拿地域挑对立，再配点阴阳怪气的标题勾人吵起来` | 1 泡 | 2 泡（`通篇…编段子` / `福建…勾人吵起来`，不再剁成 10 字碎片） |

## 开发与测试

仓库结构：

```
astrbot_plugin_smart_segment/
├── main.py              # 插件入口：on_decorating_result 钩子 + /分段测试 命令 + 防二次分段标记
├── segmenter.py         # V8 硬边界引擎（protect → 硬句末/省略号/波浪号/结构切分 → 可选 BMA 软切）
├── jev_break.py         # Jev 方案选择题 + 贝叶斯边际计算（内置容错 HTTP 客户端，超时/失败返回 None）
├── proactive_delivery.py # 主动消息分段与插话闭环（含普通回复防二次分段守卫）
├── typing_pacer.py      # 拟人打字间隔引擎
├── _conf_schema.json    # 配置 schema
├── metadata.yaml        # 插件元信息
├── tests/
│   ├── fixtures/corpus_replies.json  # 216 条纯模板合成压测语料（不含真人昵称与私人对话）（供不变量压测）
│   ├── test_offline.py        # V8 引擎回归与三条不变量测试（无需 AstrBot，禁外网）
│   ├── test_boundary_gating.py # 方案题/BMA/HTTP容错/超时降级测试（禁外网）
│   ├── test_hook_smoke.py     # 钩子链路与防二次分段守卫冒烟测试（禁外网）
│   ├── test_typing_pacer.py   # 打字节奏测试（需在 AstrBot 环境运行）
│   └── test_proactive_delivery.py # 主动消息与防递归压测（需在 AstrBot 环境运行）
├── docs/DESIGN.md       # V8 设计规范、校准数据与历史演进存档
├── CHANGELOG.md
└── LICENSE
```

运行测试（前三个引擎与钩子测试内置外网拦截，0 模型调用）：

```bash
python tests/test_offline.py          # 9 项 V8 引擎与不变量测试
python tests/test_boundary_gating.py  # 8 项方案题与降级纪律测试
python tests/test_hook_smoke.py       # 3 项钩子与防二次分段测试
# 以下两个需在安装了 AstrBot 的 Python 环境运行：
python tests/test_typing_pacer.py         # 7 项打字节奏测试
python tests/test_proactive_delivery.py  # 10 项主动消息与热重载防递归测试
```

调试单条文本（离线纯规则预览）：

```python
from segmenter import segment
print(segment("第一句话。第二句话，里面有个逗号。"))
# ['第一句话。', '第二句话，里面有个逗号。']（软切需传入 Jev 计算的 soft_scores）
```

## 开发与测试

仓库结构：

```
astrbot_plugin_smart_segment/
├── main.py              # 插件入口：on_decorating_result 钩子 + /分段测试 命令
├── segmenter.py         # V6 分段引擎（protect → 结构/句末/软切 → 自适应打包）
├── jev_break.py         # 可选的 Jev 辅助断句（失败静默回退）
├── _conf_schema.json    # 配置 schema
├── metadata.yaml        # 插件元信息
├── tests/
│   ├── test_offline.py  # 引擎回归测试（独立运行，无需安装 AstrBot）
│   └── test_hook_smoke.py  # 桩 AstrBot 模块，走通 main.py 钩子全链路
├── docs/DESIGN.md       # 语料标定、设计推导与前后对照
├── CHANGELOG.md
└── LICENSE
```

运行测试（任意 Python 3.10+ 均可，无第三方依赖）：

```bash
python tests/test_offline.py       # 9 组引擎回归
python tests/test_hook_smoke.py    # 钩子全链路冒烟（桩模块）
```

调试单条文本：

```python
from segmenter import segment
print(segment("今天去超市买了好多东西，累死了，你呢"))
# ['今天去超市买了好多东西', '累死了，你呢']
```

## 版本记录

完整变更见 [CHANGELOG.md](CHANGELOG.md)。

- **0.5.0** — V8 架构重构：硬边界骨架永不合并（省略号整体不劈断不合并、`~` 短前缀宽容、句末/换行永不缝合）+ Jev 方案选择题贝叶斯边际软切（顿号/冒号永不切、超时只走硬边界）；废除 V6 配额凑段与 `_cap_merge`
- **0.4.0** — 新增主动消息分段（覆盖定时任务 `send_message_to_user` 与 `Context.send_message`）：25 字准入、带图文字切分+图片置末、私聊插话停发+`mark_as_temp` 备注续接、群里 @Bot 合并收口、连续工具衔接间隔
- **0.3.0** — 新增拟人打字发送间隔（TypingPacer）：第 1 条微顿、后续按构思+打字速度+长尾建模，三档速度预设 + `inner_habitat` 作息联动 + 非文本组件独立间隔，不改动核心文件
- **0.2.2** — 空格/中文/行内分点识别（第一处冒号断开、每点单独气泡）+ Jev 迁到 AstrBot 判断模型接口 + 软边界语义打分/过长段安全多刀切分
- 0.2.1 — 语义边界分级：`。！？` 硬句末直接成条、`；：` 强语义点优先于逗号、时间/比例冒号保护、句末后不再误吞受保护片段
- 0.2.0 — V6 自适应引擎重构：段长随总长缩放、聊天 `，；：` 软切、结构化语义单元
- 0.1.3 — 列表编号变体识别（无空格/括号编号）
- 0.1.2 — P5 结构化分段（多行/列表/链接）
- 0.1.1 — 数字区间 `~`、英文缩写 `A.R.O.N.A` 保护
- 0.1.0 — 首个版本（三阶段引擎）

## 作者

AcceleratorYue

## 许可

[MIT](LICENSE)
