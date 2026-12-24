# E2 场景文件格式（scene/1）与模拟器语义

一个场景 = 一个 JSON 文件，描述一段时间里演示工厂的生产安排、背景事件、埋入的根因（0–3 个）、可选整改和核查噪声。模拟器按场景与随机种子生成：故障上报（口语文本，标「合成」）、结案（停机分钟、维修人）、结构化事件、每班暴露量（运行小时）。侦探与基线只能通过产品入口看到**可观测部分**；场景文件本身（答案、说明、整改）只给判题与核查回报用。

机器可校验的定义见 `schemas/scene.schema.json`；字段多写、拼错都会被拒（不允许额外字段）。写完用 `validate` 与 `leakcheck` 自检（见 `commands.md`）。

## 1　顶层字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `schema_version` | 是 | 固定 `"scene/1"` |
| `scene_id` | 是 | 字母数字、`-`、`_`，≤ 40 字符，全集唯一 |
| `title` | 是 | 中文标题，建议含「合成」 |
| `synthetic` | 是 | 固定 `true` |
| `factory` | 是 | 固定 `"demo-yc-autoparts-v1"` |
| `start_date` | 是 | 第 0 天的日期，如 `"2027-01-04"`（日期影响周几与休息日） |
| `days` | 是 | 14–120；**建议 28–42**（正式运行按天调用平台模型，天数直接决定花费） |
| `seed` | 是 | 非负整数；同一场景同一种子结果完全可复现 |
| `signal_strength` | 是 | `strong` / `medium` / `weak` / `none`（空白对照用 `none` 且不得有根因） |
| `tags` | 否 | 自由标签，如 `仅口语`、`暴露量混杂`、`双根因`、`弱信号`、`空白对照` |
| `notes` | 否 | 编写者备注（侦探不可见） |
| `production` | 否 | 生产计划与暴露量，见 §2 |
| `roster` | 否 | 排班与记录开关，见 §3 |
| `streams` | 否 | 背景事件流，见 §4 |
| `materials` | 否 | 来料、耗材、备件批次，见 §5 |
| `ambient` | 否 | 车间温度、湿度，见 §6 |
| `root_causes` | 否 | 埋入的根因，0–3 个，见 §7 |
| `fixes` | 否 | 整改选项，见 §8；有根因的场景至少 1 条对的、1 条看似合理但错的 |
| `verification` | 否 | 核查噪声与回报说法，见 §9 |
| `report_style` | 否 | 上报文本风格、干扰短语池，见 §10 |
| `leak_terms` | 否 | 场景级禁止词（上报文本不得出现），见 §11 |

日期范围一律写 `[起始日, 结束日]`，**0 起算、含两端**，且结束日 < `days`。

## 2　生产计划与暴露量（`production`）

- `hours`：每班默认运行小时 `{"A": 7.5, "B": 7.5, "C": 6.0}`；缺省用工厂默认（同上）。
- `rest_weekdays`：休息日（0=周一 … 6=周日），缺省 `[6]`；休息日所有生产设备 0 小时。
- `jitter`：每班运行小时的随机扰动比例（默认 0.08，即 ±8%）。
- `overrides`：按顺序套用，**后写的覆盖先写的**。每条：`equipment`（设备编号、产线代码 `L1`–`L4`/`UT` 或 `"*"`）、`shifts`（默认三班）、`days`、`hours`（绝对值 0–8）或 `factor`（乘在当前值上）二选一。

语义：设备在班次开始时开机，连续运行 `hours` 小时；故障停机期间不运行，结构化暴露量记的是**扣除停机后的实际运行小时**和产量（运行小时 × 设备类型的每小时产量）。公用设施（空压机、冷水机）每班运行小时 = 其服务设备当班的最大值。

**暴露量混杂**就靠它制造：例如夜班只开 3 小时，夜班原始次数少但每小时故障率高；或某台设备某周加开，原始次数多但每小时故障率正常。

## 3　排班（`roster`）

- 默认排班见 `factory.json` 的 `default_roster`：每条产线每班固定操作人，维修人 A 班 MT01、B 班 MT02、C 班 MT03。
- `overrides`：`role`（`operator` / `technician`）、`code`、`equipment`（operator 必填）、`shifts`、`days`；后写的覆盖先写的。
- 每张异常单的**上报人** = 该设备当班操作人（公用设施由当班维修人上报），上报人代号**总是**记在异常单里。
- 每次故障的**维修人** = 故障发生时当班维修人。
- `logged`（默认 true）：每班暴露量里是否带当班操作人代号。
- `repairer_logged`（默认 true）：结案记录里是否带维修人代号。设为 false 时，「某人修过就复发」只能从口语里看出来。

## 4　背景事件流（`streams`）

每条：`stream_id`、`kind`、`assets`、`label`（结构化记录里显示的中文标签，**只写现象，不写因果**）、`days`，以及下面三选一的发生方式：

- `rate.per_hour`：各班每运行小时的平均次数（泊松）。设备类事件按该设备当班运行小时；`utility_alarm` 按该公用设施当班运行小时；`PD-01` 按全厂当班最大运行小时。事件时刻在当班运行时段内均匀分布。
- `schedule`：显式列表 `{day, shift, minute?, attrs?}`；`minute` 是**班内**第几分钟（0–479），缺省随机。
- `interval_days`：只用于 `pm_service`（保养、润滑），每台设备首次在 `[0, interval)` 天内的一个确定偏移，之后每隔 `interval_days` 天一次，都在 A 班 08:30–13:30。需要 `component`（部件编号）。

`kind` 取值：

| kind | assets | 说明 |
| --- | --- | --- |
| `utility_alarm` | 公用设施编号 | 供气压力低、冷却水温高、电压波动等 |
| `changeover` | 设备或产线 | 换模、换型 |
| `param_change` | 设备或产线 | 工艺参数或程序变更；`component` 填参数编号（如 `IM.hold_time`），`schedule` 的 `attrs` 可写 `from`、`to` |
| `pm_service` | 设备或产线 | 预防性保养或润滑；记录里带部件和当班维修人 |

- `logged`（默认 true）：是否进入结构化事件记录。false 表示真实发生（可作为根因的触发）但没人记录。
- `spoken`（可选）：`{within_minutes, prob, phrases}`。事件发生后 `within_minutes` 分钟内，相关设备（公用设施报警 → 该设施及其服务的设备；其他 → 事件所在设备）的故障上报里，以概率 `prob` 顺带说出一句 `phrases` 里的话。

## 5　批次（`materials`）

每条：`lot`（批次号，全场景唯一）、`material`（物料名）、`kind`（`raw_material` / `consumable` / `spare_part`）、`supplier`（可选）、`equipment`、`days`（**多段**使用区间的列表）、`logged`、`spoken`。

- `logged` = true：每段使用区间开始时，每台设备产生一条 `material_change` 结构化事件（带 `lot`、`material`）。
- `spoken`：使用期间，这些设备的故障上报里以概率 `prob` 顺带提到批次（`within_minutes` 对批次不起作用）。
- 一台设备同一天可以有多个批次在用（模拟器不检查互斥），请自行避免歧义。

## 6　环境（`ambient`）

列表，每项一个变量：`variable`（`temperature` / `humidity`）、`start`、`trend_per_day`、`shift_offsets`（各班偏移，如夜班更冷）、`noise`（正态标准差）、`logged`。每天每班一个读数 = `start + trend_per_day × 天 + 班次偏移 + 噪声`；`logged` 时每班开始后 5 分钟产生一条 `ambient_reading` 事件（资产 `WS`）。

## 7　根因（`root_causes`）

| 字段 | 说明 |
| --- | --- |
| `rc_id` | 场景内唯一 |
| `summary` | 编写者对根因的说明（侦探不可见；判题、泄漏检查使用） |
| `answer` | 标准答案，见 §7.1 |
| `active_days` | 根因生效区间 |
| `factor` | 生效条件（机制），见 §7.2 |
| `effect` | 作用对象与强度，见 §7.3 |
| `visibility` | `structured` / `spoken_only` / `mixed`，见 §7.4 |
| `clues` | 线索短语：`{prob, phrases}`，见 §7.5 |
| `detect_prob` | 可选，覆盖场景级核查灵敏度 |
| `leak_terms` | 本根因的禁止词 |

### 7.1　答案（`answer`）

- `type`：见 `root_cause_types.json`。
- `key`：关键取值。实体类必须写规范编号：`shift` 写 `A/B/C`；`operator` 写 `OPxx`；`maintenance_induced` 写 `MTxx`；`material_lot` 写场景里的 `lot`；`utility` 写 `AC-01/AC-02/CH-01/PD-01`；`environment` 写 `temperature/humidity`；`changeover` 固定写 `changeover`；`maintenance_interval` 写故障模式编号（如 `PR.lube`）；`process_change` 写参数编号（如 `IM.hold_time`）；`other` 写简短中文描述并必须给 `judge_hint`。
- `aliases`：判题也接受的写法（如批次的简写、口语里的叫法）。
- `accepted_types`：判题也接受的其他类型（根因本身横跨两类时用，如「夜班的供气」可同时接受 `shift`）。
- `scope.equipment`：影响范围（设备编号、产线代码或 `"*"`），必须与 `effect.equipment` 有交集；`scope.fault_categories` 可选，仅作说明。
- **关键取值必须能从可观测数据里看出来**（结构化记录或口语），否则谁也无法命中；口语里的叫法请收进 `aliases`。

### 7.2　生效条件（`factor.kind`）

| kind | 参数 | 何时成立（对某台设备、某一时刻） |
| --- | --- | --- |
| `always` | — | 一直成立（在 `active_days` 内） |
| `shift` | `shifts` | 当前班次在列表里 |
| `operator_on_duty` | `operator` | 该设备当班操作人是此人 |
| `technician_recent_repair` | `technician`, `within_hours` | 该设备**最近一次**维修是此人做的，且结束不超过 `within_hours` 小时 |
| `lot_in_use` | `lot` | 该设备当天在用此批次 |
| `after_event` | `stream`, `within_minutes`, `same_asset` | 该事件流最近 `within_minutes` 分钟内发生过事件；`same_asset=true` 时只算发生在本设备上的事件（换模、参数变更） |
| `ambient` | `variable`, `above` 或 `below` | 当班环境读数高于 / 低于阈值 |
| `service_overdue` | `stream`, `days_above` | 距该设备在该保养流里最近一次保养超过 `days_above` 天（场景开始前的上一次保养按确定偏移推算） |
| `all_of` | `factors` | 所列条件同时成立 |

### 7.3　效应（`effect`）

- `equipment`：受影响设备；`modes`：受影响故障模式（必须属于这些设备的类型，见 `factory.json`）。
- `multiplier`（> 1，≤ 50）：条件成立期间，这些设备上这些模式的故障率乘以 `1 + (multiplier − 1) × 强度`。
- `trigger_prob`（0–1，**只能配 `after_event`**）：事件流的每次事件，对每台受影响设备（`same_asset` 时只算事件所在设备）以概率 `trigger_prob × 强度` 触发一次故障（从 `modes` 里该设备类型的模式中均匀选一个），时刻在事件后 `within_minutes` 内均匀分布；设备没在运行或正在维修则不触发。
- 两者二选一。强度默认 1，演示的强度滑块把它调到 0–1 之间。

基础故障：每台设备每种模式按 `base_rate_per_kh`（每千运行小时）随机发生；10 分钟一格，每格每台设备最多一次故障；维修停机期间不再发生。停机时长按工厂给的中位数与 P90 取对数正态，截在 5–600 分钟。

**归因**：一次故障在条件成立时发生，以「超额故障率占比」随机归给某个根因（例如乘数 4 时约 3/4 归给根因，1/4 归给基础故障）；`trigger_prob` 触发的故障全部归给该根因。归因只影响上报里是否带线索短语，不影响判题。

### 7.4　可见性（`visibility`）

- `structured`：生效条件在结构化记录里看得见（批次 `logged`、事件流 `logged`、环境 `logged`、维修人记录在案，或本身就是班次 / 上报人）。
- `spoken_only`：生效条件**不进入**结构化记录，只能从口语线索里看出来；校验器会拒绝「spoken_only 但相关记录开着」的写法，也会拒绝只靠班次或当班操作人的 spoken_only（这两项总是记录在案）。
- `mixed`：两者都有（例如事件有记录，但只有口语说得出是哪一种）。
- `spoken_only` 与 `mixed` 必须给 `clues`。

### 7.5　线索短语（`clues`）

- 归因于本根因的故障，上报里以概率 `prob` 带一句 `phrases` 里的话。
- 线索短语**只描述现象或观察**（「料摸着有点潮」「夹爪动作软绵绵的」），**不得写出原因**（不得含「因为、由于、导致、原因是」等加上根因取值的说法）。
- 非根因故障也会以 `report_style.false_clue_prob` 的概率误带线索（模拟「大家都这么说」）。

## 8　整改（`fixes`）

每条：`fix_id`、`label`（整改措施的中文描述，演示时给评委看）、`kind`、`correct`、`targets`、`residual`、`side_effect`。

- `correct=true`：必须有 `targets`（被消除的 `rc_id`）。生效后这些根因的**超额**效应乘以 `residual`（0 = 完全消除；`trigger_prob` 同样乘以 `residual`）。
- `correct=false`：`targets` 必须为空，对任何根因都没有作用；可选 `side_effect`（对某些设备某些模式的**基础**故障率乘以 `factor`，例如换新件略有改善），用来写「看似合理」的整改。
- 生效时刻由运行时决定（演示中由评委选、机制测试中固定）。

## 9　核查噪声（`verification`）

产品对一条假设派出核查任务后，模拟器以口语生成核查回报：

1. 先以概率 `inconclusive_prob` 回报「待定」（没查完、说不好）；
2. 否则，若该假设按 `judging.md` 的规则命中某个埋入的根因，以 `detect_prob`（可被根因级 `detect_prob` 覆盖）回报「证实」，其余回报「证伪」；
3. 若不命中任何根因，以 `false_confirm_prob` 回报「证实」（误证实），其余回报「证伪」。

默认 `detect_prob=0.8`、`false_confirm_prob=0.05`、`inconclusive_prob=0.1`。`phrases` 可按 `confirmed / refuted / inconclusive` 给回报说法（缺省用内置说法）；回报说法同样不得写出根因（泄漏检查会扫）。type=other 的根因在核查回报里只按 `aliases` 匹配。

## 10　上报文本风格（`report_style`）

上报文本由模板拼出：开场口头语 + 设备说法（从别名里选，可能倒装、可能省略）+ 症状说法（`factory.json` 的 `symptom_phrases`，加上 `extra_symptom_phrases`）+ 可选停机状态 + 线索短语 / 事件或批次的顺带提及 / 干扰短语（顺序随机）+ 结尾口头语。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `distractor_prob` | 0.2 | 上报带一句干扰短语的概率 |
| `distractors` | [] | 干扰短语池：与故障无关的闲话或无关观察（可以故意放「像线索的无关话」） |
| `false_clue_prob` | 0.03 | 非根因故障误带根因线索的概率（≤ 0.5） |
| `omit_equipment_prob` | 0.05 | 上报不提设备的概率（产品会追问一次，模拟的上报人会回答设备说法） |
| `dialect_prob` | 0.2 | 方言口头语的概率 |
| `extra_symptom_phrases` | {} | `mode_id → 追加的症状说法` |

## 11　泄漏检查

`leakcheck` 用场景种子跑一遍模拟器，检查：

- **不通过**：任一上报文本、事件标签、批次物料名、核查回报说法、顺带提及与干扰短语里出现场景级或根因级 `leak_terms`；任一上报文本出现某根因 `summary` 原文；线索短语里同时出现因果连接词与该根因的关键取值、别名或禁止词。
- **提示**：线索短语含因果连接词；线索短语直接写出关键取值（允许，但会更容易被发现，请自行权衡）。

每个封存场景都要附 `leakcheck` 结果文件。

## 12　编写要求（D-009 §5 第 2 条）

- E2-A 主封存集：**≥ 12 个有根因场景 + ≥ 4 个空白对照**；E2-B 备用封存集：**≥ 6 个有根因 + 2 个空白**。
- 有根因场景中 **≥ 1/3 的根因仅口语可见或在结构字段之外**（`visibility` 为 `spoken_only`，或 type=`other`）。
- 必须包含：暴露量混杂、双根因、弱信号；不同根因类型尽量分散。
- 开发文档 §2.3 与评审文件里点名过的根因（夜班供气不足、润滑周期过长、来料批次、操作习惯、维修引入、换模后首件、天热回路过载等）**只占少数**。
- 强、中、弱的建议口径（用 `preview` 看「按根因归因」的条数）：根因生效后 14 天内归因故障 ≥ 12 条为强，6–11 条为中，≤ 5 条为弱；`signal_strength` 按此标注。
- 强、中信号场景的根因建议在第 7 天之前生效，保证 14 天发现窗口完整落在场景内。
- 所有场景过 `validate` 与 `leakcheck`；文件冻结后由思考对话生成 `MANIFEST.sha256`。
