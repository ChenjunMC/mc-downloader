# MC 下载器

Minecraft Java 版的下载 / 安装工具。核心思路就一句：**先把该下的东西全部并发地从镜像下完，再让安装器本地离线装** —— 所以不会卡在 95%。

![界面](preview.png)

---

## 为什么值得用

其他启动器装 NeoForge 卡在 95%，不是网络断了，是安装器的下载策略问题：它单线程、按顺序从 `maven.neoforged.net` 拉几十个 jar，国内直连经常只有几 KB/s 甚至超时；而最后几个恰好是最大的文件（`neoforge-x.y.z-universal.jar`、打完补丁的 client），进度条就永远停在那儿。

这个工具把顺序换了：

| 步骤 | 做法 |
| --- | --- |
| 1. 先解析 | 读安装包里的 `install_profile.json` / `version.json`，一次拿到全部依赖清单（含 SHA-1、大小） |
| 2. 再下载 | 16 路并发 + 连接复用，每个文件多源候选，慢就自动换源，断点续传 + SHA-1 校验 |
| 3. 最后本地装 | 官方安装器加 `--offline`，只做解包 / 打补丁，不联网，几十秒结束 |

安装器的配置文件里本来就写着 `mirrorList`，说明它设计上就允许走镜像，只是大部分启动器没用。

## 功能

- **多源并发下载**：内置 BMCLAPI（版本清单 / 客户端 / 依赖库 / 资源文件 / NeoForge Maven 全代理），官方源兜底
- **随时换源**：勾选启用、▲▼ 调顺序、点「测速」看实测延迟、可加自定义镜像、可写入 `sources.json` 永久保存
- **慢速自动换源**：单个文件连续 6 秒低于 40KB/s 就换下一个源（已下字节保留续传）；全部源都慢才退化为「慢也下完」，不报错
- **断点续传**：取消、断网、关机后重开，从 `.part` 已有字节继续，校验通过的不重复下
- **自选目录**：填已有的 `.minecraft` 最好，装完 HMCL / PCL / 官方启动器直接识别
- **自选版本名**：生成 `versions/<名字>/`，自动写好启动脚本
- **零依赖**：纯 Python 3 标准库，不用 pip 装任何东西

## 快速开始

### 小白首选：直接下 exe

去 [Releases](https://github.com/ChenjunMC/mc-downloader/releases/latest) 下载 **`MC-Downloader-v1.1.0.exe`**，双击即用。

- **不用装 Python**，不用解压，不用命令行
- 首次打开会有 1～3 秒在后台解压，之后秒开
- 用完点网页右上角「**退出**」就能完全关闭（否则会留在后台）

> exe 需要 **64 位 Windows**（Minecraft 1.17 以后本来也只支持 64 位）。

### 方式二：免安装 zip

下载 `mcdl-v1.1.0.zip`，解压后双击 `启动下载器.bat`。需要 Python 3.8+。

### 方式三：clone 源码

```bash
git clone https://github.com/ChenjunMC/mc-downloader.git
cd mc-downloader
```

| 系统 | 启动 |
| --- | --- |
| Windows | 双击 `启动下载器.bat` |
| macOS / Linux | `./启动下载器.sh` |

需要 **Python 3.8+**。Windows 没装 Python 的去 [python.org](https://www.python.org/downloads/) 装，记得勾 *Add Python to PATH*。

启动后浏览器自动打开 `http://127.0.0.1:8765`。

## 界面上的四件事

- **安装内容**：纯原版 / 原版 + NeoForge
- **Minecraft 版本**：默认只列正式版，勾选后显示快照与远古版本
- **安装目录**：不存在会自动创建
- **版本名**：留空则自动生成，如 `1.21.1-neoforge-21.1.268`

点「开始下载」，右侧显示真实字节进度、速度、剩余时间、当前文件和完整日志。刷新页面会自动接管进行中的任务。

## 换源

镜像要兼容 BMCLAPI 的路径规范：

```
<镜像>/mc/game/version_manifest_v2.json     ← 版本清单
<镜像>/version/<id>/json                    ← 版本 JSON
<镜像>/version/<id>/client                  ← 客户端 jar
<镜像>/libraries/<maven 路径>                ← 依赖库
<镜像>/assets/<hash前两位>/<hash>             ← 资源文件
<镜像>/maven/<maven 路径>                    ← NeoForge 等 Maven 依赖
```

想永久保存自定义源，在工具同目录建 `sources.json`：

```json
{
  "sources": ["https://mirror.example.com"]
}
```

## 命令行

```bash
# 只装原版
python -m mcdl install --mc 1.21.1 --dir "D:/MC/.minecraft"

# 装 NeoForge，自定义版本名
python -m mcdl install --mc 1.21.1 --neoforge 21.1.268 --dir "D:/MC" --name "1.21.1-我的整合"

# 看某个 MC 版本能装哪些 NeoForge
python -m mcdl list --mc 1.21.1

# 指定源顺序与并发
python -m mcdl install --mc 1.21.1 --neoforge 21.1.268 --dir . --source bmclapi,official --threads 32

# 只起 Web 界面
python -m mcdl serve --port 8765
```

## 实测

都在 Linux 沙箱里真跑过：

| 场景 | 结果 |
| --- | --- |
| 原版 1.21.1 全量（含 3913 个资源文件，885MB） | 3913/3913 校验通过，0 个 `.part` 残留 |
| NeoForge 21.1.268（1.21.1） | `--offline` 安装成功，18 秒完成打补丁 |
| NeoForge 1.20.1-47.1.106（旧 Forge 线） | binarypatcher 打补丁、注入 profile 成功 |
| 断点续传 | 强制中断留 5 个 `.part`，重开 56 秒续完 |
| 生成的启动脚本 | 两个版本都跑到 ModLauncher 加载完成，最后停在 `glfwInit`（沙箱无显示器），说明 classpath / 模块路径 / 原生库正确 |
| exe 打包版（Wine 模拟 Windows） | 自解压、启动服务、拉 931 个版本清单、完整装完 1.20.1（67/67 文件）全部通过；重复双击正确复用单实例 |

## 已知限制

- 只支持 **NeoForge**，Forge / Fabric / Quilt 安装流程不同，没做
- NeoForge **1.20.1** 走旧的 Forge 线（`net.neoforged:forge`），需要 Java 17，会自动处理但略慢
- NeoForge 最后打补丁必须本地有 Java（纯原版不需要）；工具会自动挑满足版本要求的 Java，也可手动指定
- 微软正版登录没做，只负责把游戏文件装好
- exe 由 NSIS 自解压 + 嵌入式 Python 组成，个别杀软可能对"自解压 exe"敏感，误报时加信任即可

## 目录结构

```
mcdl/
  sources.py    下载源定义与 URL 改写
  net.py        HTTP 引擎：连接复用、断点续传、并发、校验、重试、慢速换源
  game.py       原版安装：版本清单 → 版本 JSON → 客户端 / 库 / 资源
  neoforge.py   NeoForge 安装：解析安装包 → 预下载依赖 → 离线跑安装器
  launch.py     生成启动脚本
  java.py       Java 探测
  job.py        任务编排与进度
  server.py     本地 Web 服务（标准库 http.server）
web/index.html  前端界面
```

更细的说明见 [使用说明.md](使用说明.md)。

## License

[MIT](LICENSE)
