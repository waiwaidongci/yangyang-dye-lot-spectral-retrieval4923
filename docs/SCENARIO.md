# 染厂逐批色样光谱操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-spectrum-profile` | version |
| 2 | `activate-spectrum-profile` | activation |
| 3 | `ingest-swatch` | admitted |
| 4 | `ingest-swatch` | admitted |
| 5 | `certify-lot` | control_version |
| 6 | `certify-lot` | control_version |
| 7 | `recall-dye-lots` | total, policy_version |
| 8 | `recall-dye-lots` | HTTP 422 |
| 9 | `issue-blend-proposal` | status, key |
| 10 | `ingest-swatch` | admitted |
| 11 | `get-swatch` | source |
| 12 | `stage-spectrum-profile` | version |
| 13 | `activate-spectrum-profile` | activation |
| 14 | `recall-dye-lots` | total, policy_version |
| 15 | `certify-lot` | control_version |
| 16 | `recall-dye-lots` | total |
| 17 | `activate-spectrum-profile` | activation, version |
| 18 | `recall-dye-lots` | total, policy_version |
| 19 | `ingest-swatch` | admitted |
| 20 | `recall-dye-lots` | total |
| 21 | `blend-proposal-history` | 动作执行成功 |
