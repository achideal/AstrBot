# AstrBot 私有部署说明

> 这份文档记录本 fork 的用途、服务器部署形态、自定义改动和待办事项。
> 目的是让下一次接手的人（或未来的自己）不用重新摸索一遍。
>
> **本仓库是公开仓库，严禁在此写入任何密钥、密码、Token 或他人 QQ 号。**
> 所有敏感值只写“存放在哪个文件”，值本身留在服务器上。

---

## 1. 这个 fork 用来做什么

在上游 AstrBot 的基础上加了一套**代码执行审批机制**，把机器人部署到一台低配云服务器上，
接入一个 QQ 小号，让非白名单用户也能使用代码执行能力，但必须经过管理员私聊批准。

三个核心需求：

1. 让 bot 能在隔离沙箱里执行 Python，处理用户发来的 CSV / Excel（提取、汇总、清洗）。
2. 管理员和指定好友可以直接执行；其他人触发执行时，框架主动私聊管理员申请，
   管理员回复 `yes` 才放行。
3. 修改代码后能方便地更新到服务器（本地改 → 推到服务器 → 重启生效）。

---

## 2. 部署形态

```
                      腾讯云轻量服务器（4 核 / 4G 内存 + 4G swap）
┌──────────────────────────────────────────────────────────────────┐
│                                                                  │
│  Docker 网络 astrbot-net（bridge）                                │
│   ├─ astrbot   官方镜像 + 挂载本仓库源码  → 127.0.0.1:6185        │
│   ├─ astrbot   同时监听 0.0.0.0:6199（供协议端反向连接）          │
│   └─ llbot     QQ 协议端（OneBot v11 实现）→ 127.0.0.1:3080       │
│                                                                  │
│  Docker 网络 bay-network（bridge，独立）                          │
│   ├─ bay       沙箱控制面，绑内网 IP:8114                          │
│   └─ ship      沙箱运行时，由 bay 动态创建，用完销毁              │
│                                                                  │
│  数据卷 bay-data（bay 数据库 + credentials.json）                 │
└──────────────────────────────────────────────────────────────────┘
```

### 为什么分两个网络

沙箱里跑的是别人/模型临时写的代码，是整条链路里最不可信的部分。
把沙箱放在独立的 `bay-network` 里，它就：

- 找不到 `astrbot` 这个主机名，碰不到存着大模型 API Key 的配置；
- 碰不到 `llbot`，偷不走 QQ 登录态；
- 只能访问 `bay`（必须，否则执行结果回不来）。

已在服务器实测验证过：

| 测试 | 结果 |
|---|---|
| 沙箱访问 astrbot:6185 | 被拦住 |
| 沙箱访问 llbot:3080 | 被拦住 |
| 沙箱访问 bay:8114 | 通 |
| 沙箱访问公网 | **通**（如需更严格可关） |

### 端口策略

**所有管理端口都不对公网开放**，一律通过 SSH 隧道访问：

```bash
ssh -f -N -L 6185:127.0.0.1:6185 -L 3080:127.0.0.1:3080 ubuntu@<服务器IP>
```

映射关系：

| 容器端口 | 绑定方式 | 用途 | 访问方式 |
|---|---|---|---|
| 6185 | `127.0.0.1:6185:6185` | AstrBot WebUI | SSH 隧道 |
| 3080 | `127.0.0.1:3080:3080` | LLBot WebUI | SSH 隧道 |
| 6199 | `6199:6199` | OneBot 反向 WS | 仅 Docker 内网 |
| 8114 | `<内网IP>:8114:8114` | 沙箱 API | 仅服务器内网 |

云厂商防火墙只需要保留 22。

---

## 3. 服务器目录结构

```
/opt/astrbot/
├── src/                    ← 本仓库（git 工作区，容器挂载到 /AstrBot）
│   ├── data/               ← 运行时数据（已被 .gitignore 忽略）
│   │   ├── cmd_config.json         AstrBot 主配置
│   │   ├── code_approval.json      审批机制配置（本 fork 新增）
│   │   └── data_v4.db             SQLite：消息、会话、平台消息历史
│   └── deploy-server/      ← 本目录：部署文件
│       └── .env            服务器本地变量（小号 QQ 号等），已被 gitignore
├── bay/
│   ├── config.yaml         沙箱配置（含随机 API Key）
│   └── cargos/             沙箱持久化工作区
└── llbot-data/             QQ 登录态、插件数据、Auth Token
```

---

## 4. 自定义代码：代码执行审批机制

### 4.1 设计

所有工具调用都会经过同一个入口 `FunctionToolExecutor.execute`。
在这里加一道检查，就能做到一个也漏不掉，而核心代码只改动几行，便于日后合并上游更新。

```
用户发消息 → AI 决定调用工具 → 入口处检查
  ├─ 不在受控名单 / 未启用 → 原样放行（保持上游行为）
  ├─ 管理员本人 → 直接放行
  ├─ 白名单内，或 10 分钟内已获批 → 直接放行
  └─ 其他 → 私聊管理员申请 → 等待回复
       ├─ yes → 放行，并记录 10 分钟免审
       └─ no / 超时 → 拒绝，把原因作为工具结果返回给模型
```

几个关键设计点：

- **等待放在工具计时之外**：审批发生在工具开始执行之前，等待时间不计入工具超时。
- **管理员回复不进 LLM**：`yes` / `no` 在消息流水线最前面就被截走，
  AI 永远看不到这条消息，避免模型被审批内容带偏。
- **用 contextvar 传递“已批准”标记**：只对当前这一次工具调用生效，
  不会影响其他人同时进行的调用。
- **复制沙箱外的文件永远需要单独审批**：即使对方在白名单里，
  只要要复制的不是这条消息自带的附件，就必须重新问一次，防止模型被骗去读配置文件。
- **默认关闭**：没有配置文件时行为与上游完全一致，便于回退。

### 4.2 改动文件清单

新增：

| 文件 | 作用 |
|---|---|
| `astrbot/core/approval/__init__.py` | 包说明 |
| `astrbot/core/approval/state.py` | “本次调用已批准”的上下文变量 |
| `astrbot/core/approval/manager.py` | 审批主体：配置读取、判定、通知、等待、回复解析 |
| `tests/unit/test_code_approval.py` | 14 项单元测试 |

修改（共 3 处，尽量小）：

| 文件 | 改了什么 |
|---|---|
| `astrbot/core/astr_agent_runtime/tool_executor.py` | 在工具入口插入审批检查，抽出原逻辑为 `_execute_dispatch` |
| `astrbot/core/astr_agent_runtime/tools/computer_tools/util.py` | 管理员检查开头加 2 行：已批准则跳过 |
| `astrbot/core/pipeline/waking_check/stage.py` | 加 4 行：截获管理员的审批回复 |

### 4.3 受控工具名单

在 `manager.py` 的 `GATED_TOOLS` 里。当前包括：

- 执行：`astrbot_execute_shell`、`astrbot_execute_python`、`astrbot_execute_ipython`、`astrbot_shell_session`
- 文件：`astrbot_file_write_tool`、`astrbot_file_edit_tool`、`astrbot_upload_file`、`astrbot_download_file`
- 浏览器 / 桌面：`astrbot_execute_browser*`、`astrbot_run_browser_skill`、`astrbot_cua_*`

**不**受控（只读，且沙箱内只能看到 `/workspace`）：
`astrbot_file_read_tool`、`astrbot_grep_tool`

### 4.4 配置文件

`data/code_approval.json`（模板见 `deploy-server/code_approval.json`）：

```json
{
  "enabled": true,
  "admin_id": "<管理员QQ>",
  "whitelist": ["<管理员QQ>", "<好友QQ>"],
  "timeout": 60,
  "grant_ttl": 600
}
```

- `admin_id`：接收审批消息的人，必须已经加 bot 为好友，否则私聊发不出去
  （发不出去时按拒绝处理，不会卡住）。
- `grant_ttl`：一次 `yes` 之后，同一人在同一会话内免审的秒数。
- 这个文件在 `data/` 下，已被 gitignore，不会进仓库。

### 4.5 审批消息长什么样

```
【审批 #3】群 123456 中的 昵称(10001) 请求调用 astrbot_execute_python（通过后 10 分钟内该用户在此会话免审）
Python 代码：
import pandas as pd
...(超过 300 字会截断)
60 秒内回复 yes 放行 / no 拒绝（多条待审时回复 yes 3）
```

回复规则：

| 回复 | 效果 |
|---|---|
| `yes` | 只有一条待审时放行 |
| `no` | 只有一条待审时拒绝 |
| `yes 3` / `no #3` | 指定编号 |
| 多条待审但只回 `yes` | 提示需要带编号，不执行 |
| 在群里回、或写成 `yes please` | 不算审批，正常走消息流程 |

### 4.6 测试

```bash
python -m pytest tests/unit/test_code_approval.py -q
```

覆盖：白名单直通、审批后免审复用、拒绝、超时、多条按编号、
复制非附件文件强制单独审批、通知失败降级为拒绝、沙箱模式权限放行。

**注意**：`tests/unit/test_wakeup_pipeline.py` 里有一项在跑整批测试时会偶发失败，
在未修改的上游代码上同样失败，属于上游既有的不稳定测试，与本 fork 无关。

---

## 5. 关键配置现状

`data/cmd_config.json` 里与本部署相关的项：

| 配置项 | 值 | 说明 |
|---|---|---|
| `provider_settings.computer_use_runtime` | `sandbox` | 必须在沙箱里执行，`local` 等于没有隔离 |
| `provider_settings.sandbox.booter` | `shipyard_neo` | 沙箱驱动 |
| `provider_settings.sandbox.shipyard_neo_endpoint` | `http://<内网IP>:8114` | |
| `provider_settings.sandbox.shipyard_neo_profile` | `python-default` | 1 核 1G，只开 filesystem / shell / python |
| `provider_settings.computer_use_require_admin` | `true` | 保留上游的管理员限制，靠审批机制放行 |
| `admins_id` | 仅管理员本人 | 好友不要加进来，好友的权限由白名单控制 |
| `provider_ltm_settings.group_icl_enable` | 待定 | 群聊上下文注入，默认关闭 |
| `provider_ltm_settings.group_message_history_enable` | 待定 | 群聊消息持久化，默认关闭 |

**权限分层原则**：能执行代码 ≠ 是管理员。管理员能改配置、跑管理指令；
白名单只是“执行代码免审批”。两者分开授予。

### 沙箱预装环境

实测 Ship 镜像自带：`pandas`、`numpy`、`openpyxl`、`matplotlib`、`scipy`、`bs4`、`requests`，
Python 3.13，工作目录 `/workspace`。CSV / Excel 处理开箱即用。

---

## 6. 部署与更新流程

GitHub 上的 fork 只作为**代码存档和备份**。服务器访问 GitHub 很不稳定
（实测 `raw.githubusercontent.com` 和 `git clone` 都超时），所以**部署不走 GitHub**。

```
本地修改 → git push server → 服务器 reset 到最新 → 重建容器 → 健康检查
```

### 服务器本地变量

因为本仓库是公开的，所有个人标识和密钥都不进仓库。
需要落地的值放在 `deploy-server/.env`（已加入 `.gitignore`），
compose 会自动读取同目录下的 `.env`：

```bash
# /opt/astrbot/src/deploy-server/.env
NTQQ_ACCOUNT=<小号QQ>
```

不填的后果只是“每次启动都要扫码登录”，不会报错。

同理 `data/code_approval.json` 里的管理员 QQ、白名单 QQ
也只存在于服务器（`data/` 已被 gitignore），仓库里只保留占位符模板。

### 一次性配置

本地仓库里的 `deploy-server/update.sh` 是服务器端的更新脚本。

服务器上的仓库配置了 `receive.denyCurrentBranch=ignore`，
所以可以直接把服务器上的工作区当推送目标。

### 日常更新

```bash
# 1. 本地改完，先跑测试
python -m pytest tests/unit/test_code_approval.py -q

# 2. 推送到服务器
git push server feat/code-approval:main

# 3. 服务器上同步工作区并重启
ssh ubuntu@<服务器IP> 'cd /opt/astrbot/src && git reset --hard main && sudo docker compose -f deploy-server/docker-compose.yaml up -d astrbot'
```

或者直接跑脚本（带健康检查，起不来自动回滚到上一个提交）：

```bash
ssh ubuntu@<服务器IP> 'cd /opt/astrbot/src && ./deploy-server/update.sh'
```

> `update.sh` 用的是 `git pull`，如果服务器上没有配置 GitHub 远程，
> 需要改成 `git reset --hard main`，或先按第 2 步从本地推送。

### 只改配置不需要重新构建

配置在 `data/cmd_config.json`，改完重启容器即可：

```bash
sudo docker restart astrbot
```

---

## 7. 运维手册

### 查看状态

```bash
sudo docker ps --format "table {{.Names}}\t{{.Status}}"
```

### 看日志

```bash
sudo docker logs astrbot --tail 100 -f
sudo docker logs llbot  --tail 100 -f
sudo docker logs bay    --tail 100 -f
```

### 审批机制是否在跑

```bash
sudo docker logs astrbot 2>&1 | grep -i approval
```

### 沙箱健康与实例

```bash
# 健康（从服务器本机）
curl http://<内网IP>:8114/health

# 当前沙箱列表（需要 API Key，见 bay/config.yaml）
curl -H "Authorization: Bearer <key>" http://<内网IP>:8114/v1/sandboxes
```

### 内存与 swap

```bash
free -h
swapon --show
```

当前配额：4G 真内存 + 4G swap。平时占用约 2G，跑代码时接近 4G，靠 swap 兜底。

### 沙箱资源调优

`/opt/astrbot/bay/config.yaml` 里针对 4G 机器做了三处下调（已在文件注释里说明）：

1. `image_pull_policy: if_not_present` —— 不在建沙箱时拉镜像（国内拉不动）
2. `warm_pool.enabled: false` + 各 profile `warm_pool_size: 0` —— 不预启动备用沙箱
3. 只保留 `python-default`，去掉 `python-data`（4G 内存）和 `browser-python`

---

## 8. 待办与未决问题

### 已确定但未实施

- [ ] **群聊上下文**：打开 `group_icl_enable`，把 `group_message_max_cnt`
      从默认 1000 改成 50。1000 条群消息一次塞进模型约 3~5 万 token，
      费用和延迟都不可接受。
- [ ] **群聊消息持久化**：是否需要，以及是否只对指定群开启
      （用 WebUI 的「管理会话配置筛选 / 管理会话配置映射」可精确到单个群）。

### 尚未验证

- [ ] **审批流程端到端实测**：用非白名单账号触发一次代码执行，
      确认私聊能收到、`yes` 能放行、`no` 能拒绝。目前只做过单元测试和
      沙箱层面的验证，没在真实 QQ 上跑过完整链路。
- [ ] `platform_message_history` 表在持久化开关关闭的情况下已有 2 条记录，
      来源未查明。
- [ ] LLBot 的第三方签名服务（Auth Token 对应的服务）具体能看到哪些数据，
      未验证。属于本方案里需要信任的外部环节。

### 可选改进

- [ ] **WebUI 加页面**：把审批机制做成可视化界面（白名单增删、审批记录、沙箱状态）。
      做法见第 9 节。
- [ ] **沙箱断网**：当前沙箱能访问公网，代码可以把数据发出去。
      如需更严格可关闭，代价是无法在沙箱里 `pip install` 新库。
- [ ] **沙箱共享目录**：如果以后需要让多人访问服务器上预先放好的资料，
      可以加一个只读目录挂进沙箱。当前不需要。

---

## 9. 改 WebUI 的方法

前端源码在同仓库 `dashboard/`（Vue 3 + Vite + pnpm），可以一起改。

```bash
cd dashboard
pnpm install
pnpm build          # 产出 dist/
```

把 `dist/` 传到服务器，然后用启动参数指定：

```bash
astrbot --webui-dir /webui-custom
```

**为什么用 `--webui-dir` 而不是覆盖 `data/dist`**：
AstrBot 会校验前端版本与主程序版本是否一致。用 `--webui-dir` 指定时
版本不一致**只警告、照样使用**；而覆盖 `data/dist` 时版本对不上可能不被采用。

---

## 10. 踩坑记录

### 镜像拉取

| 问题 | 现象 | 解决 |
|---|---|---|
| Docker Hub 直连 | `i/o timeout` | 用 `docker.1ms.run/` 或 `m.daocloud.io/` 前缀 |
| `ghcr.io` 直连 | 拉到一半 `connection reset by peer`，反复失败 | 用 `ghcr.dockerproxy.net/` 前缀 |
| `m.daocloud.io` 代理 ghcr | 该镜像不在白名单，被拒绝 | 换 `ghcr.dockerproxy.net` |

拉下来后名字带着代理前缀，容器找不到。用 `docker tag` 补一个标准名字即可，
**不需要重新下载**：

```bash
sudo docker tag <代理前缀>/astrbotdevs/shipyard-neo-ship:latest \
               ghcr.io/astrbotdevs/shipyard-neo-ship:latest
```

### 安装慢 ≠ 卡住

3Mbps 带宽约 375KB/秒。Docker 全套约 500MB 要 20 分钟以上，
AstrBot 镜像 2.87G、Ship 镜像 2.34G。长时间没输出是正常的。

### dpkg 锁

两个安装任务撞在一起会报 `Could not get lock /var/lib/dpkg/lock-frontend`。
先确认没有别的 apt 在跑，再重试。

### 中文界面里配置项名字对不上

同一个配置项有三套名字：

| 位置 | 名字 |
|---|---|
| 代码里 | `agent_computer_use` |
| 英文界面 | `Agent Computer Use` |
| **中文界面** | **「使用电脑能力」** |

按英文名在中文界面里搜是搜不到的。查界面上到底叫什么，
可以直接在前端产物里搜文案：

```bash
docker exec astrbot grep -ro "使用电脑能力" /AstrBot/data/dist/assets/*.js
```

### QQ 协议端的选型变迁

NapCat 已停止维护（仓库 README 只剩 `Ending`），Docker 镜像已下架。
当前用 **LLBot**（`linyuchen/llbot`，LLOneBot 团队的新项目），
同样实现 OneBot v11，对接方式完全一致。

**判断一个协议端项目是否还活着，不能只看 HTTP 状态码**——
`raw.githubusercontent.com` 返回 200 只说明文件存在，内容可能只剩一句“结束”。

---

## 11. 安全注意事项

1. **本仓库是公开的**。密钥、密码、Token、QQ 号一律不写进仓库，
   也不写进提交信息。值只放在服务器的 `data/` 目录（已被 gitignore）。
2. **SSH 私钥只留在本地**，不要复制到服务器，也不要进仓库。
3. **QQ 小号专用**：非官方接入方式有封号风险，不要用主号。
4. **群里有 bot 意味着群消息会流经这台服务器**，也会经过第三方签名服务。
   如果群友在意隐私，应当告知。
5. **沙箱不是万能的**：它挡住的是“沙箱外的文件和其他服务”，
   挡不住“已经递进沙箱的文件被代码读取”和“沙箱联网把数据发出去”。
6. **`bay` 需要 Docker 管理权限**（要动态创建沙箱容器），
   所以它的 8114 端口必须只绑内网，绝不能暴露公网。
