# CodeWiki 本地评测与分析环境说明

本仓库是一个基于 **CodeWiki** 的本地工作区，用来对多个开源项目进行：

- 代码结构与模块文档生成  
- 组件 / 依赖分析（如 Java/Python 组件识别）  
- 安全漏洞（CVE）分析与验证  

其中：

- `CodeWiki-src/`：CodeWiki 工具本体（含 CLI 和 Web 应用）
- 其他目录（如 `ruoyi-vue-pro-master/`, `graphrag-main/`, `Sa-Token-dev/` 等）：待分析或已分析的目标项目
- 根目录下若干 `*.py`：用于组件提取、CVE 漏洞检查等的辅助脚本（例如 `component_finder.py`, `component_module_summarizer.py` 等）

---

## 一、环境准备

### 1. 系统与基础工具

- 操作系统：建议 Windows 10+/Linux/macOS（当前环境为 Windows）
- 必须工具：
  - **Python 3.12+**
  - **Node.js ≥ 14.0.0**（用于 Mermaid 图校验）
  - **Git**

### 2. Python 虚拟环境

推荐在 `CodeWiki-src/` 下创建独立虚拟环境，避免和系统 Python 冲突。

```bash
cd CodeWiki-src

# 创建虚拟环境（Linux / macOS）
python3.12 -m venv .venv
source .venv/bin/activate

# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\activate
```

---

## 二、CodeWiki 安装与配置

本节所有命令都在 `CodeWiki-src/` 目录中执行。

### 1. 安装 CodeWiki

```bash
cd CodeWiki-src

# 开发模式安装（推荐）
pip install -e .

# 安装完整依赖（包括 Web 应用、LLM 适配等）
pip install -r requirements.txt

# 验证安装是否成功
codewiki --version
```

如 `codewiki` 命令找不到，见「常见问题」部分。

### 2. 配置 LLM / API

CodeWiki 通过 CLI 来保存模型和 API Key 配置，配置会写入当前用户目录下的配置文件，并使用系统凭证管理器保存密钥。

```bash
# 示例：配置一个模型提供方（以通用形式为例）
codewiki config set \
  --api-key YOUR_API_KEY \
  --base-url https://api.your-llm-provider.com \
  --main-model your-main-model-name \
  --cluster-model your-cluster-model-name

# 查看当前配置
codewiki config show

# 校验配置是否可用（会进行一次轻量级调用）
codewiki config validate
```

- 配置文件默认位置：`~/.codewiki/config.json`
- API Key 默认存放在系统 Keychain / Credential Manager 中

---

## 三、常用命令总览

### 1. CLI：在代码仓库内生成文档

进入任意一个待分析项目目录（例如 `ruoyi-vue-pro-master/ruoyi-vue-pro-master/`）：

```bash
# 1）进入项目
cd d:\工作文件夹\漏洞项目\codewiki\ruoyi-vue-pro-master\ruoyi-vue-pro-master

# 2）生成默认文档（输出到当前项目的 docs/ 目录）
codewiki generate
```

常用参数组合：

```bash
# 指定输出目录
codewiki generate --output ./docs-codewiki

# 提高日志详细程度（排查问题时用）
codewiki generate --verbose

# 为文档自动创建一个 Git 分支（适合开源项目）
codewiki generate --create-branch

# 生成带 GitHub Pages Viewer 的 HTML 页面
codewiki generate --github-pages

# 组合示例：详细日志 + Git 分支 + GitHub Pages
codewiki generate --create-branch --github-pages --verbose
```

生成完成后，典型输出结构示例（以某个项目下的 `docs/` 为例）：

```text
docs/
├── overview.md              # 仓库整体概览（从这里看起）
├── module_tree.json         # 模块树结构
├── first_module_tree.json   # 初始聚类结果
├── metadata.json            # 生成元信息
├── module_xxx.md            # 各模块文档
└── index.html               # 若启用 --github-pages，则提供交互式浏览
```

### 2. Web 应用：通过浏览器提交 GitHub 仓库

在 `CodeWiki-src/` 已安装并激活虚拟环境后：

```bash
cd CodeWiki-src

# 启动 Web 应用（默认 127.0.0.1:8000）
python -m codewiki.run_web_app --host 127.0.0.1 --port 8000 --reload
```

启动成功后终端会提示类似：

```text
🚀 CodeWiki Web Application starting...
🌐 Server running at: http://127.0.0.1:8000
📁 Cache directory: ...
🗂️  Temp directory: ...
```

在浏览器访问：`http://127.0.0.1:8000`

可以通过页面提交 GitHub 仓库地址，由后台自动爬取并生成文档。

### 3. 开发 & 质量相关命令（可选）

在 `CodeWiki-src/` 目录中：

```bash
# 运行测试
pytest

# 带覆盖率的测试
pytest --cov=codewiki tests/

# 代码风格检查（如果安装了 ruff/black/mypy，可使用）
ruff codewiki
black codewiki
mypy codewiki
```

---

## 四、配置要点和目录说明

### 1. CodeWiki-src 项目结构（核心部分）

参考 `CodeWiki-src/DEVELOPMENT.md` 的精简版：

- `codewiki/cli/`：命令行入口与子命令实现
  - `main.py`：`codewiki` 主入口
  - `commands/`：`config`, `generate` 等子命令
- `codewiki/src/be/`：后端分析逻辑
  - `dependency_analyzer/`：基于 Tree-sitter 的多语言依赖分析
  - `cluster_modules.py`：模块聚类与分解
  - `agent_orchestrator.py`：多代理文档生成调度
- `codewiki/src/fe/`：Web 前端与 FastAPI 后端
  - `web_app.py`：Web 应用启动入口
  - `routes.py`：路由定义
- `docker/`：Docker 部署相关文件（可选）
- `pyproject.toml`：项目元数据、依赖和 `codewiki` 脚本入口
- `requirements.txt`：完整运行时依赖（包含 Web/LLM 等）

### 2. 当前工作区根目录（本仓库）

典型结构：

- `CodeWiki-src/`：工具本体
- `xxx-main/`, `xxx-dev/`：多个被分析的开源项目
- `component_finder.py` / `component_module_summarizer.py` 等：
  - 用于：
    - 解析 CodeWiki 生成的 `docs/`、`overview.md`、`metadata.json`
    - 抽取组件信息、模块信息
    - 结合 CVE 脚本进行安全分析

这些辅助脚本的调用方式一般类似：

```bash
# 示例：在仓库根目录调用一个辅助脚本
python component_finder.py
python component_module_summarizer.py
```

（具体参数可根据后续习惯再补充）

---

## 五、常见问题与排错指南（“跑不出来”时看这里）

### 1. `codewiki: command not found` 或 PowerShell 提示无法识别命令

**可能原因：**

- 虚拟环境未激活
- `pip install -e .` 未成功
- 使用的 Python 不是 3.12 环境

**排查步骤：**

1. 确认在 `CodeWiki-src/` 目录下：

   ```bash
   cd CodeWiki-src
   ```

2. 激活虚拟环境：

   ```bash
   # Windows
   .\.venv\Scripts\activate

   # Linux / macOS
   source .venv/bin/activate
   ```

3. 重新安装：

   ```bash
   pip install -e .
   pip install -r requirements.txt
   ```

4. 再次执行：

   ```bash
   codewiki --version
   ```

---

### 2. 运行 `codewiki generate` 报 Python/Tree-sitter 相关错误

**常见报错类型：**

- 找不到某个 `tree_sitter_*` 模块
- `Tree-sitter parser not found` 或类似信息

**处理建议：**

1. 确认已经安装完整依赖（尤其是 Tree-sitter 相关包）：

   ```bash
   pip install -r requirements.txt
   ```

2. 确保当前 Python 版本为 **3.12** 且虚拟环境正确激活。

3. 若仍然失败，可尝试：

   - 升级 `pip` 再重新安装：

     ```bash
     python -m pip install --upgrade pip
     pip install -r requirements.txt --force-reinstall
     ```

   - 检查是否使用了非官方 Python 发行版导致 C 扩展编译失败。

---

### 3. 生成文档时报 LLM / API 错误（认证失败、请求失败等）

**典型症状：**

- 提示 `401 Unauthorized` / `403 Forbidden`  
- 请求超时或连接失败

**排查步骤：**

1. 使用 CLI 校验配置：

   ```bash
   codewiki config show
   codewiki config validate
   ```

2. 确认：

   - `--api-key` 是否正确、未过期
   - `--base-url` 是否是当前模型提供方的正确 API 地址
   - `--main-model`、`--cluster-model` 是否为该提供方支持的模型名

3. 若有公司代理 / 防火墙：

   - 检查是否需要设置 `HTTP_PROXY` / `HTTPS_PROXY`
   - 先用 `curl` 或 `requests` 简单请求验证网络是否畅通

---

### 4. Web 应用起不来或访问失败

**常见情况：**

- 命令执行后没有监听端口
- 浏览器访问 `http://127.0.0.1:8000` 报连接失败
- Windows 防火墙弹出警告

**排查步骤：**

1. 确认命令执行正确（在 `CodeWiki-src/` 下）：

   ```bash
   python -m codewiki.run_web_app --host 127.0.0.1 --port 8000 --reload
   ```

2. 检查终端输出是否出现 `Server running at: http://127.0.0.1:8000`。

3. 如果端口被占用，可以换一个端口，例如：

   ```bash
   python -m codewiki.run_web_app --host 127.0.0.1 --port 8080
   ```

4. Windows 下如弹出防火墙提示，允许本地网络访问。

---

### 5. 处理大型仓库时非常慢或内存占用过高

CodeWiki 对大仓库（几十万行以上）会进行多级模块拆分，时间和内存消耗会明显增加。

**缓解建议：**

- 在目标项目目录中忽略无需分析的目录（如 `node_modules/`, `dist/`, `.git/` 等）
- 先在中小型仓库上验证流程，再跑特别大的项目
- 在 CLI 中开启 `--verbose`，观察卡在了哪个阶段（依赖分析/模块聚类/LLM 调用）

---

## 六、推荐使用流程（本仓库场景）

1. **准备环境**：在 `CodeWiki-src/` 中创建并激活虚拟环境，安装依赖。  
2. **配置 LLM**：使用 `codewiki config set` 配好 API Key、Base URL 和模型名。  
3. **选择目标项目**：例如 `ruoyi-vue-pro-master/ruoyi-vue-pro-master/`、`graphrag-main/graphrag-main/` 等。  
4. **生成文档**：在目标项目根目录执行 `codewiki generate`，生成 `docs/` 文档。  
5. **后处理分析**：回到仓库根目录，运行辅助脚本（如 `component_finder.py`, `component_module_summarizer.py` 等）对文档和源码进行组件/CVE 分析。  
6. **遇到问题**：优先参考上面的「常见问题与排错指南」，无法解决再看 `CodeWiki-src/DEVELOPMENT.md` 或上游 CodeWiki 仓库的 issue。

