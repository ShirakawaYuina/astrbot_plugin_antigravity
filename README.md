# AstrBot Antigravity CLI 模型适配器 (`astrbot_plugin_antigravity`)

本插件专为 **AstrBot** 设计，通过集成 Google 官方推出的 **Antigravity CLI (`agy`)**，将其作为对话模型提供商（`antigravity_cli`）接入 AstrBot 生态。

通过底层长连接常驻 **ACP (Agent Client Protocol)** 会话池与多层安全沙箱，插件可在保障宿主系统绝对安全的前提下，以**秒级低延迟**流式调用 Gemini 3.8、Claude 4.6、GPT-OSS 等全系顶级对话模型，并完整支持图片理解、联网搜索与 AstrBot 插件生态工具调用。

---

## 🌟 核心特性

1. **常驻 ACP 协议池（秒级低延迟）**：
   - 彻底摒弃传统 CLI 单次进程冷启动方案（传统方案单次调用需 15~20 秒），底层通过 `agy acp --stdio` 建立长连接协议通道与多会话池。
   - 对话响应延迟大幅降低至 **~3 秒**，支持打字机式平滑流式输出（Streaming）。

2. **纯聊天沙箱安全隔离**：
   - 针对聊天机器人场景进行了深度权限收敛，自动下发沙箱策略。
   - **彻底禁止**本地终端命令执行、系统文件读写与本地浏览器操纵，杜绝模型产生恶意越权行为，保障宿主机/Docker 容器绝对安全。

3. **内置联网搜索能力**：
   - 支持安全放行 `search_web` 与 `read_url_content` 权限。
   - 当遇到时效性或需要实时检索的问题时，模型可自主检索互联网最新网页资讯并归纳回答。

4. **AstrBot LLM 工具调用桥接**：
   - 打破 CLI 工具与 AstrBot 原生生态的壁垒。
   - 允许模型调用 AstrBot 本体及其他插件注册的 `@filter.llm_tool` 工具（如表情包发送、群管理、自定义技能等），实现“用 Antigravity 驱动 AstrBot 工具链”。

5. **多模态与多轮上下文支持**：
   - 完整支持多轮历史会话上下文拼接。
   - 自动检测并提取消息事件中的图片，转译为 ACP 原生 Image 结构体，支持图像理解与多模态问答。

6. **Token 统计与健康状态监测**：
   - 适配 AstrBot Token 追踪规范，准确统计并上报每轮对话的输入/输出 Token。
   - 提供丰富的运维管理指令，支持随时查看 ACP 常驻状态、可用模型列表与快速连通性测试。

---

## 🤖 支持模型列表

插件支持 Antigravity CLI 所能调用的全系官方模型，常见模型包括：

- `gemini-3.8-flash-low`（轻量低推理，速度最快）
- `gemini-3.8-flash-medium`（平衡推理强度）
- `gemini-3.8-flash-high`（深度推理）
- `claude-sonnet-4-6`（Anthropic Claude 4.6 Sonnet）
- `claude-opus-4-6-thinking`（Anthropic Claude 4.6 深度思考）
- `gpt-oss-120b-medium`（开源大规模权重模型）

---

## 🛠️ 安装与使用准备

### 第一步：获取与安装 Antigravity CLI (`agy`)

- **Linux / Docker 容器环境**：
  在容器或服务器终端内执行官方安装脚本：
  ```bash
  curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- -d /AstrBot/data/plugin_data/astrbot_plugin_antigravity/bin
  ln -sf /AstrBot/data/plugin_data/astrbot_plugin_antigravity/bin/agy /usr/local/bin/agy
  ```
  *(插件也会自动检测 `plugin_data/astrbot_plugin_antigravity/bin/agy` 或系统 `PATH` 路径)*

### 第二步：网络代理配置（国内环境必需）

访问 Google 官方服务需要海外网络支持。推荐在服务器部署轻量代理容器（如 `mihomo`）：
- 容器内代理地址一般为 `http://mihomo:7890`；
- 宿主机代理地址一般为 `http://127.0.0.1:7890`。

### 第三步：账号授权登录（首次必须）

首次使用需要进行一次交互式 Google OAuth 授权：

```bash
docker exec -it \
  -e HTTP_PROXY=http://mihomo:7890 \
  -e HTTPS_PROXY=http://mihomo:7890 \
  -e HOME=/AstrBot/data/plugin_data/astrbot_plugin_antigravity/home \
  astrbot agy -p "hello"
```

1. 终端将输出一段类似 `https://accounts.google.com/o/oauth2/auth?...` 的授权网址；
2. 复制该链接在浏览器中打开，登录并完成 Google 账号授权；
3. 将浏览器生成的授权码粘贴回终端并按回车；
4. 鉴权凭证将持久化在 `plugin_data/astrbot_plugin_antigravity/home` 中，后续无需重复登录。

---

## ⚙️ 在 AstrBot 中配置

1. 打开 AstrBot 管理面板 -> **服务提供商** -> **添加提供商**：
   - **提供商类型**：选择 `antigravity_cli`
   - **模型名称**：填写 `gemini-3.8-flash-low`（或上述支持的其他模型名）
   - **代理地址**：`http://mihomo:7890`（根据实际网络填写）
2. 在 AstrBot 管理面板 -> **插件配置** -> `astrbot_plugin_antigravity` 中可微调以下选项：

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `proxy` | `http://mihomo:7890` | 访问 Google 服务的全局代理地址 |
| `allow_web_search` | `true` | 是否允许模型使用 `search_web` 联网检索 |
| `enable_astrbot_tools` | `true` | 是否允许模型调用 AstrBot 插件注册的工具函数 |
| `timeout` | `180` | 单轮对话响应最大等待超时（秒） |
| `enable_sandbox_flag` | `true` | 启动 ACP 时是否附加 `--sandbox` 安全隔离标志 |
| `cli_path` | `""` | 自定义 `agy` 二进制路径（留空则自动查找） |

---

## 💬 管理与诊断指令

在支持 AstrBot 指令的聊天窗口或 WebUI 调试台中可发送以下指令：

- `/agy status`：查看 ACP 会话池状态、当前代理通路、沙箱策略与可执行文件路径。
- `/agy models`：在线拉取当前账号在 Antigravity 平台中可用的全部模型列表。
- `/agy test [模型名]`：快速测试指定模型的连接延迟与回包情况（如 `/agy test claude-sonnet-4-6`）。

---

## 📄 运行资源参考

- **空闲状态**：未发生会话时进程按需调度，物理内存占用 **0 MB**。
- **运行状态**：常驻 ACP 进程（`agy acp`）物理内存 (RSS) 仅约 **160 MB**，轻量高效，适合 1G~2G 内存的云服务器长期稳定运行。
