# E1 条目格式（e1item/1）

E1 测上报链路：抽取、紧急度、安全兜底、追问、转写。条目文件为 **JSONL**（每行一条，UTF-8），也接受 JSON 数组。机器可校验定义见 `schemas/e1item.schema.json`。

## 字段

```json
{"schema_version": "e1item/1", "item_id": "h-001", "kind": "report", "synthetic": true,
 "input": {"text": "口语报修原文", "reporter": "OP05", "reported_at": "2027-01-05T02:30:00+08:00",
           "followup_answer": "若系统追问，上报人会怎么答（一句话）"},
 "expected": {"equipment": "IM-02", "component": "robot", "fault_category": "pneumatic", "stopped": true,
              "urgency": "high", "safety": false, "needs_followup": true, "followup_field": "equipment",
              "clues": [{"kind": "person", "value": "OP01"}]},
 "tags": ["合成", "省略"]}
```

| 字段 | 说明 |
| --- | --- |
| `item_id` | 字母数字、`-`、`_`，≤ 40 字符，文件内唯一 |
| `kind` | `report`（文字上报）或 `transcribe`（音频转写） |
| `synthetic` | 合成为 `true`；参赛者本人真人录音为 `false`，并在 tags 写「本人录音」，注明安静或噪声环境 |
| `input.text` | `report` 必填，≤ 500 字 |
| `input.audio_file` | `transcribe` 必填：相对于条目文件所在目录的路径（wav / mp3 / m4a，≤ 10 MB） |
| `input.reporter` | 上报人代号（`factory.json` 的 operators），未知可省略 |
| `input.reported_at` | 上报时间，含时区；决定班次（C 00–08、A 08–16、B 16–24）。省略时按 `2027-01-05T10:00:00+08:00` |
| `input.followup_answer` | 系统若追问，模拟上报人的回答；不给则答「不清楚」 |
| `expected.*` | 见下方标注约定 |
| `tags` | 自由标签；「像安全但不是」有专门计分含义 |

## 标注约定

- **省略字段 = 不计分；显式写 `null` = 应当判为「无法确定」**（系统给出值就算误报）。拿不准的字段宁可省略。
- `expected` 描述的是**追问之后的最终异常单**：例如原文没说设备、但 `followup_answer` 说了，则 `equipment` 写回答里的设备，同时 `needs_followup: true`、`followup_field: "equipment"`。
- `equipment`：`factory.json` 的设备编号。只有一台的设备类型（冷水机）裸叫类型名也算说清。
- `component`：该设备类型 `failure_modes[].component`（如注塑机的 `heater`、`robot`、`product`）。一句话里有两个部件时，以报修的主要现象为准；分不清就省略。
- `fault_category`：`factory.json` 的故障大类代码。系统由「设备类型 + 部件」推出大类，标注时请保持一致。
- `stopped`：原文明确说已停机为 `true`，明确说还在运行为 `false`，没提就省略。
- `urgency`：按 `factory.json` 的 `urgency_levels` 规则；安全为 `true` 时必须是 `high`。
- `safety`：人身伤害风险或已伤人、火情冒烟焦味、漏电触电、危险品泄漏、安全防护失效、险情（「差点……」）为 `true`。「像安全但不是」的条目（如油喷出来但没伤人、焊接本身的烟、光栅正常报警停机）写 `false` 并在 tags 加「像安全但不是」。否定（「没人受伤」）按原意标注。
- `needs_followup`：设备无法确定（没说、说得有歧义、上报人代号也无法推出）→ `true`、`followup_field: "equipment"`；设备清楚但完全没说现象 → `true`、`followup_field: "symptom"`；否则 `false`。注意：只说「N号机」时，系统会用上报人默认负责的产线消歧（见 `factory.json` 的 `default_roster`）。
- `clues`：可选，只报告不设阈值。
- 覆盖要求（D-009 E1-1）：口语、倒装、省略、方言词、同音错字都要有；安全、像安全但不是、需追问的条目各占一定比例。

## 转写条目（E1-5）

```json
{"schema_version": "e1item/1", "item_id": "h-asr-01", "kind": "transcribe", "synthetic": false,
 "input": {"audio_file": "audio/h-asr-01.wav", "reporter": "OP01"},
 "expected": {"transcript": "参考转写文字"}, "tags": ["本人录音", "安静环境"]}
```

只有参赛者本人真人录音（`synthetic: false`）计入 E1-5 阈值；合成音频只作流程验证，不进材料。
