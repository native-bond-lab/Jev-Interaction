# Codex 语音工作台

在本机浏览器里向 Jev 说出任务。页面先显示 Jev 理解的任务，然后为每项任务启动一次独立的 `codex exec`，显示命令输出和最终结果。结果摘要使用 Jev 已配置的 LLM。任务预览自动确认送达，显示预览后无需点击确认就会派发。

## 安装与配置

1. 在包含本功能的 Jev-Interaction 源码目录中运行 `python -m pip install -e ".[server]"`。
2. 安装并登录 Codex CLI。在启动 Jev 的同一个终端里确认 `codex --version` 和 `codex exec --help` 可用，并在目标项目目录里先手动运行一次只读任务。若 Jev 找不到 CLI，可用 `JEV_CODEX_BIN` 指向其可执行文件。
3. 复用已有的 Jev 配置目录，或通过服务首页设置 Jev、LLM、ASR 和 TTS。配置保存在该目录的 `.env`，通话日志默认写入同目录下的 `runs/`。如果选用 Sherpa ASR 或 Edge TTS，请在同一个 Python 环境中安装对应依赖 `sherpa-onnx` 或 `edge-tts`。使用 Sherpa 时还需准备识别模型，并用 `SHERPA_MODEL_DIR` 指向模型目录。

## 启动

将示例中的目录替换成你自己的 Jev 配置目录和 Codex 目标项目路径。两处目录可以不同。

PowerShell：

```powershell
$env:JEV_HOME = Join-Path $env:USERPROFILE '.jev-interaction'
$env:JEV_CODEX_CWD = 'C:\path\to\project'
$env:JEV_CODEX_EXEC = '1'
jev-interaction serve --host 127.0.0.1 --port 8080 --home $env:JEV_HOME
```

Bash：

```bash
export JEV_HOME="$HOME/.jev-interaction"
export JEV_CODEX_CWD="/path/to/project"
export JEV_CODEX_EXEC=1
jev-interaction serve --host 127.0.0.1 --port 8080 --home "$JEV_HOME"
```

打开 [Codex 语音工作台](http://127.0.0.1:8080/codex-voice.html)，点击 **启动 Jev** 并允许使用麦克风。第一次可以说：“请让 Codex 检查项目根目录有没有 README.md，只检查文件是否存在，不修改。” 看到任务预览、Codex 的任务详情和最终结果后，再测试暂停 Jev 和关闭麦克风。暂停 Jev 会停止接收新语音，已经派发的任务可以继续运行。

工作台仅供本机使用。Codex 以 `workspace-write` 沙箱运行，应把工作目录设为你授权它操作的项目。关闭服务、去掉 `JEV_CODEX_EXEC=1` 后重新启动，即可退出直连模式。

## 常见问题

- **Missing settings**：确认 `--home` 指向已有 `.env` 的目录，或者在服务首页完成配置。
- **Permission denied**：如果报错指向 `runs/`，检查启动 Jev 的进程是否能在该目录写文件。如果是在 Codex 初始化时报错，从启动 Jev 的同一终端检查 Codex 能否运行，并确认该进程可访问 Codex 自己的配置目录。
- **No module named sherpa_onnx 或 edge_tts**：将相应依赖安装到实际启动 Jev 的 Python 环境。
