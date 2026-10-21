# 作业登记与预检接口（1.0）

`scripts/job_preflight.py` 提供独立的只读 PDF 登记入口，不改变现有 V2.4 命令：

```powershell
python -X utf8 scripts/job_preflight.py register --request C:/project/requests/standard-a.json
```

命令将 JSON 结果写入 stdout。退出码固定为：`0 ready`、`2 blocked`、`3 rejected`、`4 conflict`。stdout 包含 `status`、`code`、`job_id`、`output_files`、`next_steps`；成功登记及幂等重放另含 `artifact_sha256`，列出三份产物的 SHA256。不会把 PDF 文本、环境变量或 PDF 后端错误写入 stdout。

## 请求与路径策略

请求必须是无重复键的 UTF-8 JSON 对象，schema 版本为字符串 `1.0`，字段如下：

```json
{
  "schema_version": "1.0",
  "job_id": "ISO-EXAMPLE-2026",
  "standard_id": "USER-CONFIRMED-STANDARD-ID",
  "edition": "USER-CONFIRMED-EDITION",
  "source_pdf": "C:/project/inputs/standard.pdf",
  "job_root": "C:/project/esa-jobs",
  "policy_path": "C:/project/esa-policy.json"
}
```

`job_id` 必须是安全的单个目录名。所有请求路径均为绝对本地路径。作业根须已存在，并且与策略中的一个 `job_roots` 项完全一致。策略示例：

```json
{
  "schema_version": "1.0",
  "job_roots": ["C:/project/esa-jobs"],
  "review_vault_roots": ["C:/project/independent-review"],
  "production_roots": ["C:/project/production-vault"]
}
```

作业根和独立审核库根须已存在；生产根可以尚未创建。三类路径不能相互交叠。策略是调用者提供的边界配置，不证明该调用者拥有真实业务授权；不得把正式生产库列为允许作业根或审核库根。源 PDF 所在目录须与作业、审核及生产路径范围分开。

路径解析拒绝符号链接、Windows 重解析点、越界目标及 Windows 保留目录名。目标固定为所选作业根下的 `job_id` 目录；正式库和 Vault 不会被写入。

## 登记结果与恢复

成功或合法的依赖阻断会在作业目录保存：

- `manifest.json`：标准号、版次、规范化源路径、源 SHA256、物理页数、输入身份、策略签名、作业目录及状态。
- `capabilities.json`：实际探测的本机 PDF 计页依赖、选择的计页方法，以及 `ocr_executed=false`、`network_performed=false`。
- `preflight-report.json`：状态、阻断代码、可执行下一步、输入前后哈希和其他产物的内容哈希；自身包含去掉 `report_sha256` 后的规范化内容哈希。

身份 `input_identity` 是标准号、版次和源 SHA256 的规范化 JSON 元组哈希，不含作业编号或源路径。相同请求重放返回原状态和产物哈希，不修改时间或文件。相同身份换路径或换 `job_id` 会在新清单中标明重复来源；同一 `job_id` 改输入、版次、路径或策略形成冲突。已有目录缺产物、产物被改动或链接替换会拒绝重放且不覆盖。异常中断可能留下不完整目录；人工检查后使用新 `job_id`。

优先调用本机 `pypdf` 读取物理页数；不可用或读取失败时尝试本机 `pdfinfo`。两者都不存在时，合法作业目录会保存 `blocked` 报告、空页数及安装/配置后的新编号重试步骤。加密、损坏或无法读取的 PDF 也阻断。脚本不安装组件、执行 OCR、连接网络、保存 PDF 副本或覆盖原件。

`scripts/job_contract.py` 提供后续作业 CLI 可复用的稳定入口：

```python
from pathlib import Path
from job_contract import validate_job_manifest

registration = validate_job_manifest(Path("C:/project/esa-jobs/ISO-EXAMPLE-2026/manifest.json"))
manifest = registration["manifest"]
capabilities = registration["capabilities"]
preflight_report = registration["report"]
```

默认只接受完整的 `ready` 登记；同时验证所有必需产物不是符号链接/重解析点、清单与策略根匹配、策略 SHA256 未变、源 PDF SHA256 未变，以及各产物内容哈希一致。预检自身处理已有 `blocked` 登记时显式使用 `require_ready=False`。输入变化、策略变化或产物损坏都会抛出带稳定 `code` 的 `ContractError`；调用者应阻断后续作业，不自行修补历史文件。

`ready` 只说明源文件和本机页数预检完成，不代表正文完整、OCR 已运行、来源已人工审核、工程结论通过或产品获证。真实审核库授权和 OCR 质量由后续验收另行证明。
