# SOURCE-PIPELINE-1.0 — GitHub #3–#6 实施契约

日期：2026-10-21。状态：用户选择“1”确认 SOURCE-PIPELINE-1.0 及四组测试切入点冻结，允许按依赖顺序实施。

## 1. 范围、基线与依赖

仓库：LITMIC188/engineering-standard-analysis。本轮严格按 GitHub 编号 #3 → #4 → #5 → #6，每票单独实施和提交。

- #3：[ESA V2.5][ESA-02] 从带文本层的 PDF 生成可定位源文候选。
- #4：[ESA V2.5][ESA-03] 从扫描 PDF 调用本机 OCR 生成候选及页图证据。
- #5：[ESA V2.5][ESA-04] 呈现源文覆盖缺口和候选差异审核卡片。
- #6：[ESA V2.5][ESA-05] 让无异常普通源文自动进入后续处理。

#2 已在本地提交 a5fc70b 完成并验证；a5fc70b 是上一轮最终提交488736f的祖先。本轮统一比较/开工基线为 `488736f588fc96545ac5175b9afc25ca383e6b0f`，继续现有本地分支 `codex/esa-v25-foundation`。本地已实现不等于远端 Issue 已关闭；不修改远端 blocked 标签。

FOUNDATION-1.0、G0-ADDENDUM-1.1 的输入登记、安全边界、原件不变、证据真实性及后续抽样/质量恢复规则继续有效。本契约仅在获确认后扩展本轮 G0 至 #3–#6，不批准生产作业、专业审签或其他票。

不推送、不创建远端 PR、不合并 main、不写真实 Vault、不安装 OCR 组件或下载模型。仅运行本机已配置后端；合成测试、真实本机引擎执行和真人核验分别记录。

## 2. 共用公开协议与产物

流程边界统一为：登记 manifest + JSON 请求 → 独立 CLI → 作业目录内的 JSON/Markdown/页图 → JSON stdout 与退出码。

CLI：

```text
python scripts/source_text.py --request <JSON>          # #3
python scripts/source_ocr.py --request <JSON>           # #4
python scripts/source_review.py --request <JSON>        # #5
python scripts/source_advance.py advance --request <JSON> # #6
python scripts/source_advance.py validate --request <JSON> # #6 草稿消费校验
```

请求均为 schema_version="1.0" 的 JSON 对象，含 manifest_path、stage_id 和本阶段所需文件路径。stage_id 使用安全单目录名。每个输出阶段固定为该已登记作业下 `source-stages/<stage_id>/`；不能由正文、导入附件或后端结果决定任意写入路径。

所有入口先复用 `validate_job_manifest()` 检查 ready 登记、原始 PDF SHA、策略及登记产物；再校验本阶段输入及前置产物完整性。只接受同标准、同版次、同源 SHA 的交接；错误 schema/重复 JSON 键/不安全路径/过期或损坏产物拒绝。

每阶段最后提交 stage-manifest.json，绑定 schema、阶段类型、job/input 身份、请求签名、源 SHA、前置产物签名、状态、产物清单及哈希。外部清单、风险映射和后端配置等输入文件也绑定内容哈希，不能只按文件路径判断输入未变。已有相同请求且产物一致幂等；不同请求、坏产物或不完整目录冲突，不覆盖原件或历史阶段。新尝试使用新 stage_id，本轮不建后台调度与原地恢复引擎。

stdout 给出 status、code、output_files、next_steps，UTF-8 JSON。完成的候选/报告退出0（发现待审问题不等于程序失败）；依赖/输入证据阻断退出2；非法输入/路径退出3；已有内容或并发冲突退出4。#6 只有可形成普通内容草稿时退出0，其余未放行输出阻断及原因，不能混同专业批准。

### 2.1 共享交接字段与哈希

候选包必需字段：schema_version、job_id、input_identity、standard_id、edition、source、input_kind、producer、pages、blocks。source 包含 file、sha256、physical_pages；producer 包含 kind(text/ocr)、component、component_version、execution_kind(actual_local/controlled_test)。

pages 每项含 pdf_page、block_ids、text_status、warnings；页图存在时追加相对 image_path 和 image_sha256，不存在不能编造。blocks 每项含 block_id、kind、original_text、read_order、source、quality_status、evidence_refs；source 采用既有 file/sha256/pdf_page/page_kind=pdf/locator 字段；bbox未知为null，不虚构几何。

inventory 六个域必有，每项至少含 item_id、kind、label、source（同源 SHA 及页/块或 spans）、status(candidate/unknown)和 evidence_refs。expected_inventory 同样使用这六域和可定位对象；risk_map 顶层 source_sha256 与 blocks 数组，每项 block_id、risk_tier、rationale。未知定位或错源数据不得被当作普通通过证据。

阶段清单必需字段：schema_version、stage_type、job_id、input_identity、stage_id、source_sha256、request_sha256、inputs（role/path/sha256数组）、status、outputs（相对path/sha256数组）、manifest_sha256。清单状态表达工件提交/阻断，不能代替源文机器检查或人审状态。消费者逐一核对实际文件内容，而非仅相信清单里的声明。

所有“签名”均为内容完整性SHA256，不是电子签名或身份认证。规范化哈希复用 job_contract.canonical_json：JSON键排序、ensure_ascii=false、紧凑分隔符、末尾LF、UTF-8，拒绝非有限数字及重复键；自哈希计算时移除自身manifest_sha256字段。原始文件/图像/后端raw工件按原字节哈希，不做文本归一替换。

block_id 使用 `B-` + SHA256(规范化[input_identity,pdf_page,固定页内序号,kind])的前20个十六进制字符。item_id/card_id 分别以类型、同源定位、问题类别及对比证据身份规范化后哈希生成；相同输入必须稳定，检测到ID碰撞拒绝而不合并。不同解析器可有不同块切分，不以块ID相等作为正确性证明。

## 3. #3：文本层候选包

请求额外字段：source_lang（显式语言标记）；input_kind 为 synthetic 或 user_provided。后端复用本机已安装的 PDF 文本提取能力，优先 pypdf；缺可用提取能力明确阻断，不安装依赖。

输出：

- raw/extraction.json：保留提取器原始页面文本、全部真实物理页、空页/警告、实际提取方法；不可用候选修复结果覆盖 raw。
- candidates.json：schema1.0 包装；每块有稳定 block_id、原始文本、kind、source_lang、source（原始 PDF 路径、SHA、物理页、locator）；按物理页和固定顺序生成，身份不随 stage_id 改变。
- inventory.json：页序、章节/附录/表/图/规范引用候选清单，保留检测依据及 unknown；明确识别的是候选，不能据未检测到某对象就宣称不存在。
- preview.md：按页、按块可读预览及附件/未提取区域提示；来源可回查，始终为未审草案。

所有物理页必须出现。无文本页、混合图文区域和无法解析的附件/布局状态可见，不能静默丢弃。可从图像对象或表图标题获得清单时记录页和块；图像正文、向量图、复杂表格及未知版面不宣称重建完成。相邻页的表格不自动猜测合并关系。

不生成 source_checked、source_complete=true、source_review、approved 或人工核验结论。源文件处理前后哈希一致才提交可消费候选。

## 4. #4：一个本机 OCR 后端与页图

首个后端选择已发现的本机 `rapidocr-onnxruntime` 1.4.4。实际 Python 可执行文件和 det/cls/rec 模型路径由独立本地配置显式给出，不在源码硬编码当前用户名/盘符。配置只准固定本机适配协议，不执行标准正文提供的命令；subprocess 参数列表调用，不使用 shell 字符串。

OCR请求必有 backend_config_path，指向独立JSON配置；配置必含 schema_version、backend_kind=rapidocr_onnxruntime、python_executable、renderer_executable、models（det/cls/rec 各含绝对path与sha256）。解释器、渲染器和模型只能取自该显式配置，不能扫描用户目录后悄悄选择。适配器复核模型内容和本地组件实际版本；运行时信息缺失不能标actual_local。自动回归可显式选择backend_kind=controlled_test及测试进程参数协议，必须记录测试标记且不能用于user_provided输入。

本次只读已确认：RapidOCR 环境位于已配置 rapidocr MCP 的本地虚拟环境，三个 ONNX 文件存在；还未执行模型初始化或 OCR，故运行可用性仍需本阶段实际验证。MCP 图像工具缺少所需完整执行记录，本阶段直接适配同一引擎的本机 Python 进程。

页图使用已安装的本机 pdftoppm 渲染，默认150 DPI，显式配置只允许72–300的整数。OCR最低置信度默认为0.8，可由冻结请求中0–1的显式值覆盖；分数仅是引擎路由指标，不证明准确率。配置/渲染器/模型缺失，或模型哈希/配置不符均明确阻断；不得下载、安装或偷偷切到另一个后端。模型路径显式传入，执行前确认文件存在；输入 PDF 全页按物理页生成页图并核对数量。生成图像与 OCR 分开，失败页必须单列。

输出：pages/page-0001.png 等页图、raw/ocr.json（原始识别结果）、与 #3 共用结构的 candidates.json/inventory.json/preview.md，以及 backend-run.json。

backend-run 至少记录：实际组件名称/版本、适配代码签名、模型哈希、渲染参数、实际退出码、每页结果/错误、源/页图/raw/候选哈希；不输出凭据、任意环境变量或未经筛选的 stderr。页图路径均须位于本阶段目录内，拒绝越界、链接、错页、多页/少页及哈希漂移。

空页、空 OCR、局部失败、低可信识别和未知表图保持可定位的未决项；不是空白的证明。无法完成的候选不能伪装机器通过。

自动回归使用明确标记的 controlled_test 后端进程/故障输入验证协议；只有固定本机引擎实际调用成功才记录 actual_local。input_kind 与执行种类分开：合成扫描 PDF 上的 actual_local 可证明引擎实际执行，不能证明真实标准准确率或真人核验。不要求为本票新增受限标准材料。

## 5. #5：覆盖与差异卡片

请求：一个完整候选包、显式 expected_inventory，可选第二个同源候选包。expected_inventory 明确含 pages、chapters、normative_annexes、tables、figures、references 六个域；缺域是未知，空域只表示调用者本次清单为空，不能自动升级人工完整性。

清单对象带稳定 item_id、类型、来源物理页/块或 spans；跨页表格使用显式 spans。包清单与来源范围冲突、未知页、重复身份、缺实际附件或错误哈希均进入阻断/卡片，不凭两个候选相同认定原页正确。清单本身的来源和未决状态保留。

按物理页/明确来源位置对齐候选，不能要求不同解析器的 block_id 相等。差异至少覆盖：缺页、缺章节/规范附录/表图/引用、跨页表格覆盖不足、数字、单位、负号、标题顺序，以及候选块缺失。单位和数值不同不自动做换算或工程裁决；无法可靠对齐时标 unknown。

输出 coverage-report.json、cards.json、preview.md 与阶段清单。卡片至少含 card_id、category、status=open、风险/不确定理由、标准/版次/源 SHA、来源页/块、预期与实际位置、可回查的原始证据引用、可采取的后续动作。卡片 ID 在相同输入下稳定。没有证据不能仅给“未发现差异”的通过结论。

可选风险映射 risk_map 将源 SHA 与 block_id 绑定，标记 ordinary、safety_critical、engineering 或 unknown；它是风险路由输入，不能伪称专业批准。没有风险映射的块默认 unknown。已知安全/工程标签不能被普通标签覆盖；冲突保持待审。

## 6. #6：机器快照与草稿消费

请求：候选阶段、#5 审查阶段及其完整性签名。复核源、版本、登记、产物和审查范围一致，不信任单独修改的 pass 字符串。

可自动形成草稿的块必须同时满足：来源可追溯；机器结构/来源/覆盖检查通过；风险明确为 ordinary；该块及依赖范围没有开放异常或缺失证据。风险未知、安全关键、工程解释、图表不确定、未闭环来源一律不自动放行。

部分普通块合格时仅放行明确范围，其他块保留 blocked；缺页/来源漂移等影响范围不明的全局问题阻断整个对应标准版本/源文阶段，不连带影响独立作业。

输出 machine-snapshot.json 与 draft-input.json，记录 machine_validation=pass/blocked/partial、human_review_status=unreviewed、review_status=draft、源及依赖签名、可放行/阻断块清单、理由和 source_complete=false。继承 input_kind 和执行证据类别；controlled_test 产物只允许明确的测试草稿消费，不能混入用户真实作业。不生成 source_review、source_checked、approved 或工程结论。

validate 入口作为后续草稿消费者的公开边界，重新验证机器快照、范围、来源和工件；只返回明确普通范围的 ready_for_draft。真实 source_checked 冻结继续走原 V2.4 verify_source.py，人审及严格翻译/发布门禁不改变；机器快照不能冒充旧严格冻结产物。

## 7. 本轮 TDD 测试切入点

四票均只通过已约定的 CLI/文件协议观察行为；不测试私有函数、不给模型自评冒充真值。

1. #3：多页合成文本 PDF → 文本候选 CLI → raw/候选/清单/预览。验证页序、源 SHA、稳定块 ID、空文本/混合区域可见、缺附件/错页负例和源文件不变。
2. #4：合成扫描 PDF → 本机 OCR 适配 CLI（受控后端或实际本机引擎）→ 页图/raw/候选/执行报告。覆盖缺后端/模型、超时/非零退出、空页/局部失败、页图数量/路径/哈希错误；受控结果不得标为真实引擎运行。
3. #5：候选包及显式清单 → 审查 CLI → 覆盖报告/稳定卡片。注入缺附录、跨页表遗漏、数字/单位/负号/标题顺序差异；覆盖同候选一致但缺证据仍未闭环。
4. #6：候选与审查阶段 → advance/validate CLI → 机器快照/可消费草稿范围。普通无异常内容可推进；缺证据、未知/安全/工程风险、开放卡片、篡改快照和源漂移阻断；旧严格冻结正负例继续有效。

按依赖逐票实施、每次一个可观察行为先红再绿；新增行为测试文件与类型检查定期执行，完整套件在最后运行，必要修复后才重跑。交付实际命令、退出码、日志、哈希和未决项，不补造失败或真实调用证据。

## 8. 验收、恢复与交付

沿用已有 mypy 验证环境，新增模块纳入类型目标 Python3.12；执行单元/CLI 回归、JSON Schema、旧演示、源码构建与短路径干净解包验证。代码审核以本轮基线488736f为固定点，Standards/Spec两轴独立进行；修复全部确定问题后复核。

raw/原件不覆写，修改输入或补齐依赖后使用新阶段编号。坏产物/中断目录不自动修补为完成，旧记录留存。抽样5%且至少10、不足全查、实质错误暂停及人工闭环恢复规则沿用已确认 G0；本轮不实现 #11–#13，不借 #6 绕过其后续门禁。

受真实后端或实际资料限制时，完成不受影响的接口与合成测试，明确实际运行 blocked；不能把受控成功当作 OCR 实测、专业批准或生产恢复。后端若真实不可用，仍按本轮目标交付明确阻断能力，不安装/下载以求通过；下游真实验收状态随之保留未完成。
