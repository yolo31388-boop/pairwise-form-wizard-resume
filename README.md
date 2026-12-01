# pairwise-form-wizard-resume

## 领域

应用开发

## 主题

多步表单状态恢复与校验时效

## 说明

围绕多步表单（向导）的六类真实缺陷，逐一给出修复原语，全部集中在
`web/wizard.py` 的 `Wizard` 状态机之上：

| 缺陷 | 修复原语 | 机制 |
| --- | --- | --- |
| 回退后前序步骤内容被重置为默认值 | `wiz_step_snapshot` | 离开每步时做不可变快照，回退/重入按快照恢复 |
| 刷新后草稿丢失、回到第一步 | `wiz_draft_persist` | 完整草稿（值、字段版本、快照、当前步）写入可插拔存储，`load_wizard` 整体水合 |
| 慢返回的旧异步校验覆盖新值 | `wiz_validation_version` | 字段带单调版本号，校验结果仅在版本匹配时落地，否则计入 `stale_discarded` |
| 提交只带当前步、服务端拒收 | `wiz_submit_assemble` | 汇总所有步骤的可见字段（含版本号、步骤分组）全量组装 |
| 切换选项后隐藏字段带旧值提交 | `wiz_dependency_reset` | 按显式 `reset_rules` 清空依赖字段并递增其版本，隐藏字段排除出 payload |
| 刷新/跳步导致路由状态错乱 | `wiz_route_guard` | 前进不得跳步且当前步校验通过，回退按快照恢复，刷新做连续性检查并重定向 |

## 目录

- `web/__init__.py`
- `web/wizard.py`：6 个修复原语 + 9 个生命周期/基础设施入口（共 15 个公开函数）
  及 `Wizard` 状态机、`MemoryDraftStorage` / `FileDraftStorage` 持久化后端
- `tests/test_wizard.py`：15 个参数化契约用例
- `tests/test_scenarios.py`：六个修复点与基础设施的场景用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

当前状态：32 个用例全部通过（初始 15 个契约用例为失败状态）。

## 设计要点

- **版本即真相**：字段每次写入（含依赖清空）版本 +1，异步结果只接受当前版本。
- **快照不可变**：快照深拷贝字段状态，恢复不触碰其他步骤的数据。
- **持久化可插拔**：`DraftStorage` 接口下提供内存与本地 JSON 文件两种实现，
  文件写入走临时文件原子替换；损坏草稿由 `fallback_wizard` 隔离后兜底新建。
- **确定性可重放**：`determinism_wizard` 不使用时钟/随机数，同 seed 跨进程指纹一致；
  `replay_wizard` 按审计事件重建等价向导并比对指纹。
- **线程安全**：状态机内部用 `RLock` 串行化变更，并发压测下版本号无丢失。
