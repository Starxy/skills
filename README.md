# Starxy Skills

用于论文阅读与翻译、长内容整理、PPT 与逐字稿制作和 Zotero 文献管理的 Agent Skills 合集。每个技能以 `SKILL.md` 保存执行说明，并按需附带脚本、参考文档和资源，可通过 [Skills CLI](https://github.com/vercel-labs/skills) 安装。

## 技能目录

| 技能 | 用途 |
| --- | --- |
| [asr-polish](skills/asr-polish/SKILL.md) | 将中文、英文及混合语言的长篇 ASR 转写整理为完整阅读稿；明确声明全英文并要求译稿时，另附中文翻译。 |
| [paper-pass](skills/paper-pass/SKILL.md) | 按原文章节层级拆解单篇论文的核心观点、具体细节、关键机制与结论边界；支持速读、精读、分批阅读与局部追问。 |
| [paper-translate](skills/paper-translate/SKILL.md) | 翻译 TeX 工程、PDF 或粘贴的论文片段。全文翻译默认交付中文 PDF 和可重新构建的 TeX 工程，按需提供双语对照。 |
| [ppt-craft](skills/ppt-craft/SKILL.md) | 设计讲座、课程与汇报 PPT，组织内容、排版图表、编写逐字稿，保护手改内容并检查实际交付文件。 |
| [talk-summary](skills/talk-summary/SKILL.md) | 总结访谈、讲座、技术分享与播客，保留论点、条件、分歧和实用细节，并核对引用的原话。 |
| [zotero-library](skills/zotero-library/SKILL.md) | 通过 Zotero 官方 Web API 搜索与管理个人库、群组库，以及笔记、标签、分类和已同步附件。 |

## 安装

准备 Git，以及包含 npm / npx 的 Node.js。[当前 Skills CLI 要求 Node.js 22.20 或更高版本](https://github.com/vercel-labs/skills#install-a-skill)。在要使用技能的项目目录执行：

```bash
npx skills add Starxy/skills
```

按提示选择技能和目标工具。默认安装到当前项目；添加 `-g` 可安装到用户目录，供多个项目使用。下面以 Codex 为例：

```bash
# 安装单个技能
npx skills add Starxy/skills --skill paper-pass --agent codex

# 安装仓库中的全部技能，并跳过确认提示
npx skills add Starxy/skills --skill '*' --agent codex -y

# 仅查看可安装的技能
npx skills add Starxy/skills --list
```

将 `paper-pass` 替换为目录中的其他技能名即可选择对应技能。若需采用文件复制方式，追加 `--copy`；更多选项见 [Skills CLI 命令文档](https://github.com/vercel-labs/skills/blob/main/docs/commands.md#skills-add)。

## 使用

仓库中的技能均配置为仅由用户显式调用。在 Codex 请求中写明 `$技能名` 即可调用。

```text
$paper-pass 按章节拆解并精读这篇论文，讲清核心观点、关键机制与结论边界：<论文链接>

$asr-polish 将下面的转写整理为完整阅读稿，保留说话人和已有时间戳：<转写文本>

$ppt-craft 根据所附材料制作一场 30 分钟的学术讲座，面向有机器学习基础的听众，完成 PPT 与逐字稿。
```

在 Codex 中信任本仓库后，新会话默认使用[项目配置](.codex/config.toml)指定的模型。将技能安装到其他项目时，模型由目标项目或客户端选择。

部分技能需要额外准备：

- **Zotero 文献库管理**：需要 Python 3.10+；访问私有库或写入时配置 `ZOTERO_API_KEY`，群组库还需明确库 ID。读取公开库可明确提供库 ID 并省略密钥。
- **论文翻译**：全文翻译需要支持中文的 TeX 编译环境。仅有 PDF 时还需识别原稿版式并重建 TeX 工程，详见[论文翻译流程](skills/paper-translate/SKILL.md)。

各技能的完整输入要求、工具依赖和操作规则见目录链接中的 `SKILL.md`。

### PPT 与逐字稿制作

新建或整体重构 PPT 时，`ppt-craft` 默认在检查定稿后附上独立逐字稿。明确说明不需要即可省略。演讲者备注仅按要求写入或整理。局部修改时只处理指定的页面、讲稿或备注。

已有大纲时，技能会核对材料后沿用。未提供大纲时，先生成简要大纲 Markdown 文档，说明目录划分、总页数和汇报逻辑，默认等你确认后再制作。明确要求跳过确认时，仍会生成并交付大纲，直接继续逐页设计和制作。

PPT 页面上的展示文字不用中文句号，逐字稿和演讲者备注正常使用标点。展示研究成果时优先使用原图原表，数学公式用 LaTeX 排版。讲稿解读支撑论点的图表，省略装饰性配图的解说。

修改既有 PPT 时默认保留原样式。新建时优先使用你提供的模板，未提供模板且未指定风格时采用[学术蓝默认模板](skills/ppt-craft/references/academic-blue-style.md)。也可以指定用该模板重构既有 PPT。[16 页组会示例](skills/ppt-craft/assets/academic-blue-template.pptx)和[版式预览](skills/ppt-craft/assets/academic-blue-preview.png)以 *Attention Is All You Need* 为例展示配色与布局，实际章节和页数按汇报内容确定。

```bash
npx skills add Starxy/skills --skill ppt-craft --agent codex
```

```text
$ppt-craft 只修改这份 Markdown 逐字稿，使解释自然连贯；保留补充讲述，删除参考资料，PPT 不变。

$ppt-craft 以我最新手改的 PPT 为基础，调整第三章的图文排版并同步该章备注，保留现有样式。
```

## 仓库结构

```text
.
├── skills/                      # 可安装的技能
│   └── <skill-name>/
│       ├── SKILL.md             # 技能说明和元数据
│       ├── agents/
│       │   └── openai.yaml      # Codex 配置与调用策略
│       ├── scripts/             # 可选：工具脚本
│       ├── references/          # 可选：参考文档
│       └── assets/              # 可选：模板、图标等资源
├── scripts/check-skills.mjs     # 技能结构检查脚本
└── package.json                # 开发命令
```

## 新增与维护技能

仓库统一的技能编写、资源组织与验证要求见 [AGENTS.md](AGENTS.md#技能编写与维护)。

在仓库根目录创建技能：

```bash
npx skills init skills/my-skill
```

编辑 `skills/my-skill/SKILL.md`，填写名称、用途和执行说明。技能名使用小写字母、数字和连字符，长度不超过 63 个字符，并与目录名一致：

```markdown
---
name: my-skill
description: 说明技能的用途、适用场景和所需输入。
disable-model-invocation: true
---

# 我的技能

写明所需材料、执行步骤和预期输出。
```

同时创建 `skills/my-skill/agents/openai.yaml`。新技能默认采用显式调用：

```yaml
policy:
  allow_implicit_invocation: false
```

按需添加脚本、参考文档和资源，并更新本页的技能目录。

### 检查与本地安装

在仓库根目录执行：

```bash
npm run check
npx skills add . --list
```

`npm run check` 检查 `SKILL.md` 的必填元数据、名称格式和重名，并提示目录名与技能名的差异；`npx skills add . --list` 列出 CLI 能发现的技能。结构检查脚本只使用 Node.js 内置模块，无需先执行 `npm install`。

从本地目录安装某个技能：

```bash
npx skills add . --skill paper-pass --agent codex
```
