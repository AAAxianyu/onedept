# 命令：校验、泄漏检查、预览、运行与判题

全部在 `66-OpenCSG-盐城OPC/dev/` 目录下用项目虚拟环境执行（只在单条命令里切目录）：

```bash
cd /Users/dev2/Documents/project/hackathon/66-OpenCSG-盐城OPC/dev && .venv/bin/python -m <模块> <参数>
```

## 1　编写者自检（不调用任何模型，不联网）

| 用途 | 命令 |
| --- | --- |
| 校验场景或 E1 文件（可给目录） | `python -m onedept.contracts validate <路径> ...` |
| 泄漏检查，并把结果写成 `<scene_id>.leakcheck.json` | `python -m onedept.contracts leakcheck <场景或目录> --out <目录>` |
| 预览场景生成的上报（按班次、根因归因、设备统计与抽样文本） | `python -m onedept.contracts preview <场景> [--n 15] [--strength 1.0]` |
| 导出 JSON Schema | `python -m onedept.contracts schema --out <目录>` |
| 生成目录清单 `MANIFEST.sha256` | `python -m onedept.contracts manifest <目录>` |

`validate` 与 `leakcheck` 退出码：全部通过为 0，否则为 1。

## 2　E1 运行与判题（已实现）

```bash
python -m onedept.evals.e1 run   --items <文件或目录> --provider mock|gateway --out <运行目录> [--no-fallback]
python -m onedept.evals.e1 judge --items <文件或目录> --run <运行目录> [--out <报告.json>]
```

- 运行器为每次运行新建一个时间线数据库，逐条经产品 HTTP 入口（`POST /api/reports`，需要时 `POST /api/reports/{id}/answer`；转写条目 `POST /api/reports/audio`）提交，不绕过参数校验。
- 运行目录输出：`predictions.jsonl`（每条的最终字段、是否追问、请求编号、时延）、`run_meta.json`（run_id、provider、各角色模型、是否允许回退、条目文件 SHA-256、开始时间、耗时、本次 gateway 花费）、`e1.db`。
- 判题器先核对条目文件哈希与运行记录一致，再按 `judging.md` §4 计分，逐项对照 D-009 阈值给出「通过 / 未达」；mock 运行在报告头注明「只证明流程可用，不作材料」。
- 正式运行（保留集）：`--provider gateway --no-fallback`，由思考对话在代码冻结快照后执行一次。

## 3　E2 运行与判题（M2 实现；参数与输出格式以本节为准）

```bash
python -m onedept.evals.e2 run   --scenes <目录> --provider mock|gateway --out <运行目录>
                                 [--systems detective,b1,b2,b3] [--policy auto_check|observe]
                                 [--strength 1.0] [--no-fallback]
python -m onedept.evals.e2 judge --scenes <目录> --runs <运行目录> [--out <报告.json>] [--llm-judge gateway|off]
```

- 运行器先对每个场景跑 `validate` 与 `leakcheck`，任何一项不通过就拒绝运行。
- 每个场景一个全新的时间线数据库，各系统共用同一份上报与事件（上报抽取只做一次，避免四个系统重复花费）。模拟器逐日把当天的上报（文本 + 上报人 + 时间）、结案、结构化事件、暴露量经产品入口写入；每晚依次运行各系统一次，各系统只读截至当晚 24:00 的记录，各产出 ≤ 3 条假设、按系统分开记录。基线只读异常单、事件与暴露量，不读侦探的核查任务。
- `--policy auto_check`（侦探默认）：每晚把排名最高、尚未核查过的「建议派核查」假设派给当班维修人（模拟设备员 EQ01 确认），次日由模拟器按 `scene-format.md` §9 生成带噪声的口语核查回报，经产品入口回报并由模拟设备员确认系统建议的判定；被证伪的假设不再派单，侦探转向下一条。`--policy observe`：只出假设，不派单。基线一律 `observe`。
- 场景答案、说明、整改只留在运行器的模拟器一侧，不写入产品数据库。
- 运行目录输出：
  - `<scene_id>/<system>/nights.jsonl`：每晚一行，格式 `schemas/nightrecord.schema.json`；
  - `<scene_id>/timeline.db`：该场景的产品数据库（判题器据此复核引用）；
  - `<scene_id>/leakcheck.json`；
  - `run_meta.json`：run_id、provider、各角色模型、是否允许回退、policy、strength、systems、场景文件清单哈希、代码快照哈希（`dev/onedept/` 全部 `.py` 与配置的 SHA-256）、开始时间、耗时、本次 gateway 花费。
- 判题器按 `judging.md` §1–§3 计算 E2-1 至 E2-6，并对照 D-009 阈值；`--llm-judge off` 时 type=other 的未决项记为「待判」。
- 正式运行：`--provider gateway --no-fallback`，封存集哈希已抄入 DECISIONS 后由思考对话执行；调用失败按重试后记为该晚失败（`status = failed`），计为未发现。

## 4　产品与演示

```bash
python -m onedept.web [--port N] [--db <数据库路径>]
```

自动找空闲端口（跳过 8766）并打印实际端口；provider 由 `OPC_PROVIDER`（`dev/.env.local` 或环境变量）决定，默认 mock。Key 只放 `dev/.env.local`。
