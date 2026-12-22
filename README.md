# engineering-standard-analysis

V3 极简版重构中（`feat/v3-slim-rewrite` 分支）。旧版 V2.4/V2.5 骨架已清理，
历史快照归档在 `archive/v2.5-full-snapshot` 分支。

当前基线仅保留：

- `GLOSSARY.md`：领域词汇表
- `docs/adr/0001-slim-v3-architecture.md`：V3 极简架构决策
- `scripts/`：V3 纯工具 Python CLI 目录（工具实现见后续阶段）
- `tests/`：基线冒烟测试

运行测试：

```bash
python -X utf8 -m unittest discover -s tests -v
```

> 本文件为阶段一（#31）占位，完整重写在阶段三（#35）进行。
