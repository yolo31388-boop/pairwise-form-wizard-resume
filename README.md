# pairwise-form-wizard-resume

## 领域

应用开发

## 主题

多步表单状态恢复与校验时效

## 说明

步骤按状态快照恢复、草稿按本地持久化、校验按字段版本丢弃。

## 目录

- `web/__init__.py`
- `web/wizard.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_wizard.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
