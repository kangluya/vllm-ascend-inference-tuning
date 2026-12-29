# 故障监控与恢复

本文件供 vLLM 多机部署服务使用：部署验收通过后或直接接入已有部署时，按本文件初始化故障监控（第 1-3 章），故障事件到达当前 Pi 后按本文件执行复核、恢复和验收（第 4-5 章），用户要求停止服务时按第 6 章执行，Pi 会话结束或崩溃后按第 7 章恢复监控接管。监控进程只负责探测和 HTTP 上报，不执行恢复动作；Agent 负责监控初始化、复核、判断、恢复、验收和停止。

## 1. 监控初始化

### 1.1 选择初始化入口

根据部署所处阶段选择入口，两种入口最终都执行第 1.3 节的通用初始化步骤。

- **新部署完成后接入监控**：本次部署已经按部署流程完成验收，直接执行第 1.3 节。
- **为已有部署接入监控**：先执行第 1.2 节，核对并补齐恢复所需的部署事实；前置步骤完成后，再执行第 1.3 节。

### 1.2 为已有部署补齐前置条件

用户要求为已有部署接入故障监控时，需要用户提供逐字部署命令清单（每条命令及其所在节点）、各节点 SSH 访问方式和服务形态说明（普通多机或 PD 分离、各节点角色）。

1. 实机核对：逐节点通过 SSH 检查容器、进程、端口和 NPU 状态，把用户提供的命令清单与实机状态互证；不一致时以实机为准，并向用户澄清是清单过时还是实机存在异常；
2. 命令落盘：核对过的命令逐字写入部署目录的 deployment_report.json与commands.log；部署报告标注"接入已有部署"，记录命令来源和核对结果，后续恢复以此记录为准；
3. 接入验收：逐节点完成 NPU 健康检查，逐服务完成进程身份、readiness、通信和业务验收；接入时发现既有异常，默认先按第 5 章处理并通过验收后再监控。

### 1.3 两种入口共用的初始化步骤

执行本节前必须满足以下任一条件：本次新部署已经通过部署验收，或者已有部署已经完成第 1.2 节的核对、记录和接入验收。满足条件后按以下顺序初始化监控：

存在多个能够独立停止、重建和验收的模型服务部署时，对每个模型服务部署分别执行以下步骤。每个模型服务部署使用独立的 `deployment_key`、部署目录、monitor-manifest.json 和 systemd 单元；同一模型服务部署内部必须共同恢复的 Master/Worker 或 Prefill/Decode/Proxy/Mooncake 作为服务组件继续放在同一份清单的 `services` 数组中。多个模型服务部署可以运行在同一台控制宿主机并共享监控脚本和 Pi 通知地址，但 monitor-state.json、events、deployment_report.json 和 commands.log 必须按 deployment_key 隔离。

1. 生成 monitor-manifest.json，包含 deployment_key、control_host、监控进程可送达的 agent_notify endpoint（字段规则见第 3.2 节）、探测周期，以及每个服务的 `service_id`、稳定 `role`、deployment_mode、节点、容器或裸机进程、recovery_group、基于实机进程身份生成的必填进程检查命令、readiness、NPU 和可选日志/业务探针命令；Agent 必须根据部署命令、容器名、进程参数和实机职责填写 `role`，不能只依赖 service_id 前缀猜测；单节点模型服务使用 `inference`，KV 组件使用 `kv-master` 或 `kv-worker`，无法确认时使用 `generic` 并提示用户确认；端口、设备、挂载、环境变量和完整部署命令继续记录在 deployment_report.json 与 commands.log；monitor-manifest.json 的字段契约见本文件第 3 章；
2. 调用 Pi Extension 的 `vllm_fault_register_deployment` 注册 deployment_key 到当前 Pi 会话。从控制宿主机直接请求 agent_notify 端点的健康检查接口确认路由已生效，`deployment_keys` 已包含本 deployment_key 才算确认成功。该路由只用于唤醒 Agent，不负责看板同步。默认使用控制宿主机到 Pi 所在机器的 HTTP 直连；只有直连不可达时才使用 Pi 主动建立的 SSH 反向隧道作为备用；确认失败时停止流程，不得启动监控单元；
3. 将 Skill 中的 `scripts/vllm_fault_monitor.py` 通过 SSH 复制到控制宿主机的共享路径 `/data/boom/deployment/vllm_fault_monitor.py`，并设置为可执行；只有路由确认成功且脚本复制完成后，才能注册并启动本次部署的 systemd 监控单元；监控单元只管理监控进程，不代表被监控的裸机服务必须由 systemd 管理；
4. 监控进程启动后自行将 PID、PGID、监控开始时间 `monitor_started_at`、命令摘要、deployment_key、清单路径和巡检心跳写入 monitor-state.json；每轮全量巡检开始和结束时各原子更新一次，Agent 只读取并校验这些字段；
5. 监控进程通过 HTTP 向 Pi Extension 的 `/v1/fault-events` 上报事件，Pi 只负责唤醒 Agent。中央 SSH Pull Collector 每 30 秒调用监控脚本的 `--export-dashboard` 只读导出，读取心跳、探针和 incident 当前状态；看板只通过这条 SSH Pull 路径更新。

### 1.4 Pi Extension 的单会话监听限制

当前 `.pi/extensions/vllm-fault-events.ts` 在每个 Pi 会话中尝试监听固定的 `0.0.0.0:8765`。第一个成功监听的 Pi 会话拥有该端口；后续 Pi 会话由于端口已占用会进入非监听模式，不能接收故障事件。扩展的 `routes` 路由表和 `currentContext` 也只存在于当前 Pi 进程内存中，不能跨会话共享。

因此：

- 一个 Pi 会话可以通过多次调用 `vllm_fault_register_deployment` 登记多个 deployment_key；
- 不能在后续 Pi 会话中登记 deployment_key 后，期待同一个 `agent_notify.endpoint` 自动把事件转发到后续会话；
- 初始化或会话恢复时，必须从监控进程可达的 `/health` 确认监听会话状态、`session_id` 和 `deployment_keys`，确认目标 deployment_key 已登记后才能启动监控单元；
- 需要切换监听会话时，先停止或关闭原 Pi 会话以释放 `8765`，再在新会话重新登记全部 deployment_key，并重新确认 `/health`；
- 如果 `8765` 已被占用但无法确认监听会话归属，必须停止监控初始化或恢复流程并提示用户处理会话冲突，不能直接启动监控单元；
- Pi 会话关闭后，原会话中的内存路由和去重状态都会丢失。新会话接管时必须重新登记 deployment_key，并按第 7 章对账 `events/` 中的未解决事件。

### 1.5 中央故障监测面板

面板是可选的观察入口，不改变监控进程和 Agent 的职责边界。中央服务器运行独立的 SSH Pull
Collector，每 30 秒主动连接各控制宿主机并读取脱敏快照；Monitor 通过 Pi 只唤醒 Agent，
Agent 把诊断、恢复方案、处理进度和最终验收结果写入控制机事件文件；网页每 10 秒只读取
Collector 的 SQLite 数据。
面板和 SSH Pull Collector 都不执行探测、重启或其他恢复动作，也不采集真实业务吞吐、请求量、
token 计量或网关指标。

在中央服务器准备程序独立的 SSH 拉取配置。配置显式保存目标主机、端口、用户名、私钥路径、
`known_hosts` 路径和各 deployment 的清单路径；不读取或修改 `root` 的 `~/.ssh/config`，不在 JSON
中保存密码或私钥内容。示例见 `dashboard/ssh-pull-config.example.json`。启动顺序：

~~~bash
export BOOM_DASHBOARD_TOKEN='<shared-ingest-token>'
python3 dashboard/ssh_pull_collector.py \
  --config /etc/boom-dashboard/ssh-pull-config.json \
  --database ./dashboard-data/collector.db

python3 dashboard/dashboard_server.py \
  --source collector \
  --database ./dashboard-data/collector.db \
  --bind 0.0.0.0 \
  --port 8787
~~~

`BOOM_DASHBOARD_TOKEN` 只需要提供给中央 Collector；被监控机器不向中央服务器发起面板连接，
Pi 也不直接写入 Collector，因此不需要给 Pi 配置 Collector 地址。正式对外提供看板时，必须在 Collector 前增加 HTTPS、认证和访问
控制，不得把无认证的标准库 HTTP 服务直接暴露到公网。

SSH Pull Collector 对不同控制宿主机并发拉取，但同一轮内每个目标只执行一组顺序任务，不重叠启动
下一轮；单次 SSH 默认 15 秒超时。拉取失败时保留上一次快照，在面板标记“采集不可达”、最近成功
时间和连续失败次数，不生成模型服务 incident。恢复连接后的下一轮自动清除采集异常。

本地文件读取模式继续作为兼容和离线排查入口：

~~~bash
python3 dashboard/dashboard_server.py --source files --root /data/boom/deployment --bind 127.0.0.1 --port 8787
python3 dashboard/dashboard_server.py --source files --manifest /path/to/monitor-manifest.json --port 8787
~~~

Collector 提供 `POST /api/v1/monitor/snapshots` 和 `POST /api/v1/incidents/events` 写入接口供兼容模式使用；
看板使用只读查询 API。Pi/Agent 在诊断开始、诊断完成、等待用户、执行恢复、开始验收和
最终恢复时只通过共享入口写入控制机事件文件；SSH Pull 下一轮读取这些结构化字段并同步到看板。
SSH Pull 暂时不可达时，中央 Collector 保留上一次成功快照，并在下一轮继续拉取；Agent 不维护看板推送队列。

Agent 上报 `diagnosis` 时必须使用 `summary`、`root_cause_category`、`root_cause`、`evidence`，
按需补充 `confidence`、`uncertainties` 和 `excluded_hypotheses`；上报 `recovery_plan` 时必须使用
`strategy`、`requires_user_approval` 和对象数组 `steps`，每个步骤至少包含 `title` 和 `status`。
不能用只包含 `conclusion`、`evidence_refs` 的自由对象或字符串步骤数组代替正式字段。事件文件中的诊断和恢复字段必须符合本 Skill 的结构化字段约束；字段不完整时看板保留已有内容并提示缺失字段。

监控进程每轮仍通过状态快照刷新故障的最新观测时间和探针结果；同一 incident 的服务、恢复组、受影响服务和 signals 未变化时，不重复追加 `incident_observed` 时间线。SSH Pull 模式以事件文件中的最新 Agent 状态和诊断内容为准；Agent 状态相对中央库上一次拉取发生变化时，Collector 追加一条 `pi_agent` 时间线，携带状态、服务、节点、signals 以及当前诊断或恢复字段；状态没有变化时不重复追加。如果多个 Agent 中间状态发生在同一个 30 秒拉取周期内，面板仍只能记录实际拉到的最终状态。

## 2. systemd 监控单元

为每个 deployment_key 注册一个独立的 systemd 单元，单元名固定为 `vllm-fault-monitor-<deployment_key>.service`，只用于管理本次部署的运行周期，不配置开机自启软链。监控脚本可以共享；monitor-manifest.json、monitor-state.json、events、deployment_report.json 和 commands.log 必须位于该 deployment_key 的独立部署目录中。

### 2.1 基础监控单元

创建 `/etc/systemd/system/vllm-fault-monitor-<deployment_key>.service`，写入以下基础配置：

~~~ini
[Service]
Type=simple
EnvironmentFile=-/etc/boom/fault-monitor.env
ExecStart=/usr/bin/python3 /data/boom/deployment/vllm_fault_monitor.py --manifest /data/boom/deployment/<deployment_key>/monitor-manifest.json
Restart=on-failure
RestartSec=5
KillMode=control-group
~~~

示例中的 `<deployment_key>` 必须替换为当前模型服务部署的实际值。启用中央看板时，
`/etc/boom/fault-monitor.env` 以 `0600` 权限保存 `BOOM_DASHBOARD_TOKEN=<token>`；未启用时该文件可以不存在。
Agent 必须先完成 deployment_key 路由登记再启动 systemd 单元。用户主动停止监控时先停止该单元，防止 systemd 自动重新拉起监控进程，再使用 monitor-state.json 校验并精确处理当前进程。

## 3. 监控清单契约（monitor-manifest.json）

monitor-manifest.json 是部署完成后生成的部署事实输入，供监控进程持续探测和故障恢复 Agent 复核使用，不包含密码、私钥、Token 或其他凭据。

### 3.1 必需字段示例

~~~json
{
  "schema_version": 1,
  "deployment_key": "deployment-20261029-001",
  "deployment_dir": "/data/boom/deployment/deployment-20261029-001",
  "control_host": {
    "ssh_target": "control-host",
    "deployment_dir": "/data/boom/deployment/deployment-20261029-001"
  },
  "agent_notify": {
    "transport": "http",
    "endpoint": "http://<pi-host-ip>:8765/v1/fault-events"
  },
  "probe_timeout_seconds": 20,
  "probe_interval_seconds": 30,
  "business_probe_interval_seconds": 600,
  "services": [
    {
      "service_id": "decode-0",
      "deployment_mode": "container",
      "role": "decode",
      "host": "npu-node-a",
      "container": "decode-0",
      "recovery_group": "decode-group",
      "process_check_command": [
        "docker",
        "exec",
        "decode-0",
        "sh",
        "-c",
        "pgrep -af '<verified-process-pattern>'"
      ],
      "readiness_command": [
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--max-time",
        "5",
        "--output",
        "/dev/null",
        "--write-out",
        "\\nhttp=%{http_code}\\n",
        "http://127.0.0.1:8000/health"
      ],
      "npu_command": [
        "sh",
        "-c",
        "test \"$(npu-smi info | grep -cE '^\\| +(0|1) .*OK')\" -eq 2"
      ],
      "log_check_command": [
        "sh",
        "-lc",
        "! docker logs --since 30s decode-0 2>&1 | grep -E 'ERROR|Traceback|HCCL error'"
      ],
      "depends_on": [],
      "recovery_scope": "service"
    }
  ]
}
~~~

裸机服务不填写 `container`，直接生成宿主机上的进程探测命令：

~~~json
{
  "service_id": "decode-0",
  "deployment_mode": "bare_metal",
  "role": "decode",
  "host": "npu-node-a",
  "recovery_group": "decode-group",
  "process_check_command": [
    "pgrep",
    "-af",
    "[v]llm"
  ],
  "readiness_command": [
    "curl",
    "--fail",
    "--silent",
    "--show-error",
    "--max-time",
    "5",
    "http://127.0.0.1:8000/health"
  ],
  "npu_command": [
    "npu-smi",
    "info"
  ],
  "log_check_command": [
    "sh",
    "-c",
    "! journalctl -u vllm-decode.service --since '30 seconds ago' | grep -E 'ERROR|Traceback|HCCL error'"
  ],
  "depends_on": [],
  "recovery_scope": "service"
}
~~~

### 3.2 字段规则

- schema_version：清单格式版本；
- deployment_key：本次部署的稳定标识，用于把事件路由到当前 Pi 会话；
- `deployment_mode`：服务部署形态，支持 `container` 和 `bare_metal`；省略时兼容旧清单并按 `container` 处理。该字段按服务配置，同一部署可以包含不同部署形态的服务；
- deployment_dir：控制宿主机上当前模型服务部署的独立目录。未指定时默认使用 `/data/boom/deployment/<deployment_key>`；用户指定其他目录时使用用户指定的绝对路径。多个可独立恢复的模型服务部署不得共用该目录，避免 monitor-state.json 和 events 相互覆盖；
- control_host.ssh_target：Agent 从 Pi 容器通过 SSH 读取事件和部署资料时使用的目标；
- agent_notify.endpoint：监控进程向 Pi Extension 上报事件的 HTTP 地址，必须是监控进程可送达的地址。Pi Extension 在拥有监听器的 Pi 会话期间固定监听 `0.0.0.0:8765`；清单默认使用控制宿主机可达的 Pi 所在机器实际 IP，例如 `http://192.168.1.100:8765/v1/fault-events`，不得把监听地址 `0.0.0.0` 写入 endpoint。直连不可达时，才使用 Pi 主动建立的 SSH 反向隧道，并把 endpoint 配置为控制宿主机上的隧道落点。后续 Pi 会话不能复用同一监听端口，必须切换端口所有权并重新登记路由后才能接管。通知接口无认证，只适用于受控网络，不得暴露到公网或其他不受信任网络；
- `dashboard_publish.endpoint`：仅供允许被监控机器主动连接 Collector 的 HTTP 推送模式使用。中央 SSH 拉取模式不配置该字段，由中央服务器的 `ssh-pull-config.json` 管理连接；
- `dashboard_publish.token_env`：保存 Collector Bearer Token 的环境变量名，默认 `BOOM_DASHBOARD_TOKEN`。清单只记录环境变量名，不能记录 Token 值；
- `dashboard_publish.timeout_seconds`：单次中央上报的网络等待时间，默认 5 秒。上报在独立线程执行，失败数据保存在 `deployment_dir/dashboard-outbox/`，不能阻塞探针循环；
- probe_timeout_seconds：单次 SSH 或检查命令的最长等待时间；
- `probe_interval_seconds` 控制基础全量巡检周期；
- `business_probe_interval_seconds` 控制 `business_probe_command` 的最短执行间隔，默认 600 秒。监控启动后的第一轮会立即执行一次业务探测，后续基础巡检只执行部署形态对应的状态检查、进程、readiness、NPU 和日志探测，直到业务探测周期到期；
- `monitor-state.json` 的 `probe_round.service_results` 保存最近一轮各服务的结构化探针结果，包括 observation、probe_results、outcome、kind 和 returncode，不保存命令输出；旧状态文件没有该字段时，面板会显示“等待下一轮巡检”并继续兼容读取 `problem_services`；
- `monitor-state.json.monitor_started_at` 保存本次监控进程首次启动时间。中央面板的近 24 小时状态格子会将该时间之前的小时标为“未监控”，不会把部署接入前的时间伪装成健康记录；旧状态文件没有该字段时不推断历史监控时间；
- services：本次部署中需要持续观察的服务；
- service_id：服务实例的稳定标识，例如 `router-0`、`prefill-0` 或 `model-0`；
- role：服务身份，必须使用小写短横线格式，并由 Agent 根据部署事实填写。常见值包括 `router`、`prefill`、`decode`、`proxy`、`kv-master`、`kv-worker`、`embedding`、`reranker` 和单节点模型的 `inference`；没有可区分的组件职责时使用 `generic`。`role` 描述服务功能，不表示宿主机名称、容器名、部署形态或恢复组。新生成的清单必须填写该字段；读取缺少 `role` 的旧清单时可以兼容推断，但 Agent 应在重新生成清单时补齐；
- host：服务所在目标宿主机的 SSH 目标；
- container：`deployment_mode=container` 时的精确容器名；`deployment_mode=bare_metal` 时省略；
- recovery_group：最小恢复单元的稳定标识；同一 rank 组或角色组应使用相同值；单服务使用自身 service_id；
- `process_check_command` 是必填的进程检查命令数组。`deployment_mode=container` 时必须以 `docker exec <container>` 或 `docker top <container>` 开头；`deployment_mode=bare_metal` 时直接在目标宿主机执行，例如 `pgrep -af '[v]llm'`。监控进程通过 SSH 在目标宿主机执行该命令。将 `<verified-process-pattern>` 替换为本次部署实机核实的模型路径和参数。使用 `pgrep -f` 时，搜索表达式会出现在探针自身的命令行中，必须把其中一个有辨识度的字符改写为等价字符类以避免自匹配，例如将真实进程特征 `w8a8` 写成 `w8a[8]`：该正则仍能匹配真实的 `w8a8`，但不会匹配探针命令行中的字面量 `w8a[8]`。进程检查返回 `1` 且 stderr 为空时，表示进程不存在；其他无法确认进程状态的错误按 `probe_execution_error` 处理；
- `readiness_command` 只对自身监听 API 端口的服务配置，使用部署验收通过的命令；命令在目标宿主机执行，容器服务可以使用宿主机映射端口或显式使用 `docker exec`；
- npu_command：NPU 健康检查命令；只检查该服务实际占用的卡，不检查同节点其他服务占用的卡，避免其他服务的卡故障误报本服务；卡号和数量取自该服务部署时的设备分配（如 --device 挂载的 davinci 卡号）；示例形态（服务占用 0、1 两张卡）：`test "$(npu-smi info | grep -cE '^\| +(0|1) .*OK')" -eq 2`；
- log_check_command：可选的日志检查命令；命令退出码为 0 表示最近窗口没有匹配错误，非 0 表示发现日志错误或检查失败；容器服务可使用 `docker logs`，裸机服务可使用 `journalctl` 或日志文件；不包含 KV connector 专用判断；
- `business_probe_command` 在部署的入口服务上配置，使用本次验收通过的最小业务请求。普通多机直连 Master 的 OpenAI API，PD 分离经 Proxy 检查完整链路。该探测按 `business_probe_interval_seconds` 降频执行，避免长上下文或真实推理请求每轮重复占用服务计算资源。非流式探针直接调用 `curl` 时，保留 JSON 正文供监控识别 `error`。业务探针的 `curl` 返回 `28` 时记录为 `outcome=unknown、kind=http_timeout`，按 `probe_execution_error`处理。
- Agent 为 `readiness_command` 或 `business_probe_command` 生成直接调用 `curl` 的命令时，必须在命令数组中加入 `"--write-out", "\\nhttp=%{http_code}\\n"`，在标准输出的独立末行打印 HTTP 状态码。
- depends_on：服务依赖，值可以是依赖服务的 service_id、container、进程标识或 recovery_group；上游事件处于 processing 时，下游软信号只记录、不重复通知 Agent；
- recovery_scope：Agent 选择恢复范围时使用的部署事实。

### 3.3 清单变更与安全边界

清单生成后，部署拓扑、容器、端口、设备或原始启动命令发生变化时必须重新生成清单并重启监控。监控进程只读清单，不在运行期间修改清单。命令字段只保存经过部署验收或已部署完成的服务提供的确认的检查命令。命令结果、凭据和完整日志写入部署运行目录或脱敏日志，不写入清单；Pi Extension 默认由第一个成功绑定的 Pi 会话监听 `0.0.0.0:8765`，并继续校验已登记的 deployment_key、incident_id 和事件路径；后续 Pi 会话不能监听同一端口，路由表也不会跨会话复制。由于通知接口无认证，只允许在控制服务器可达的受控网络中使用，不得暴露到公网或其他不受信任网络。拥有监听器的 Pi 会话关闭时释放监听端口。

## 4. 故障事件处理

收到 Pi Extension 通知后：

1. 通过 control_host 的 SSH 读取 events/incident-<incident_id>.json；
2. 读取同一 `deployment_key` 下历史 `events/incident-*.json`，按第 4.1 节复盘相似故障及上次处理结果；
3. 读取 monitor-manifest.json、deployment_report.json 和 commands.log；
4. 通过 SSH 重新检查服务、deployment_mode、容器或进程、端口、NPU、日志和通信；
5. 判断故障类型和影响范围；
6. 选择恢复动作；
7. 通过 SSH 按 deployment_mode 执行恢复；
8. 通过 readiness、通信、模型身份和真实 completion 验收；
9. 通过控制宿主机上的共享监控脚本更新同一个 incident 文件的 Agent 字段，并保留 Monitor 字段。

事件状态：

~~~text
detected
  ↓
processing
  ↓
recovered / recovered_degraded / failed / waiting_for_user

detected / failed / waiting_for_user
  └─ 基础探针连续 3 个完整巡检轮次健康，且真实 business_failed 已由业务探针明确恢复
       ↓
  recovered_observed
~~~

`signals` 列出已确认信号。Agent 结合 `observation`、可用的 `last_observation` 和 `evidence` 复核。若有 `probe_results`，可查看失败原因和 HTTP 状态码。收到 `probe_execution_error` 时，查看检查项、`kind`、确认次数、退出码和 stderr，先复核检查命令或 SSH、部署形态对应的执行链路。确认错误出在本次生成的命令时，按第 5.1.2 节修正并复跑。遇到 HTTP `4xx` 时，优先复核地址、认证、请求参数或限流，取得服务故障证据后再决定是否重启。监控事件是事实证据，不是最终故障结论。单次探测不足以支持高风险恢复时，先补充检查。业务探针超时时 Agent 必须结合并发请求量、排队、readiness、进程、NPU、日志和通信状态复核原因；证据指向暂时性高业务量且基础状态健康时，记录为高负载导致的超时，不执行重启，总结完成并在后续业务检查时重新判断。

事件文件由监控进程创建，并可能在 Agent 处理期间继续追加观测证据。Monitor 和 Agent 必须通过同一个按 incident 加锁的更新入口读改写，不能直接整份覆盖事件文件。Agent 必须遵守以下写入边界：

- 将事件中由监控进程生成的标识、信号、观测和证据字段视为只读，不得删除或覆盖；
- Agent 更新必须通过以下共享入口完成；载荷中的 `status` 会被转换为 Agent 所有的 `agent_status`，不会覆盖 `monitor_status`：

  ~~~bash
  ssh <control_host> "python3 /data/boom/deployment/vllm_fault_monitor.py --update-incident /data/boom/deployment/<deployment_key>/events/incident-<incident_id>.json" <<'EOF'
  {"status": "processing", "diagnosis": {}}
  EOF
  ~~~

  入口只接受 Agent 字段 `status`、`agent_status`、`diagnosis`、`recovery_plan`、`recovery` 和 `validation`，写入时会在锁内重新读取最新事件；其他字段会被拒绝。Agent 不得写入 `monitor_status`、signals、observation 或 evidence。
- Agent开始处理时将 Agent 状态设为 `processing`，并只补充 `diagnosis`（故障判断及依据：结论、指向本事件 `evidence` 条目的证据引用、排除的假设）、`recovery`（恢复执行记录：选择的恢复策略与范围、尝试次数、实际执行的动作、SSH 和部署形态对应的操作及结果、是否使用备用节点）和 `validation`（验收记录：readiness、通信、模型身份和真实 completion 的逐项验收结果）；
- 完成验收后将 Agent 状态设为 `recovered`、`recovered_degraded`、`failed` 或 `waiting_for_user`。事件的有效 `status` 由 `monitor_status` 和 `agent_status` 综合计算；监控观察到恢复时保留 `monitor_status=recovered_observed`，不被 Agent 的 `waiting_for_user` 覆盖。`failed` 和 `waiting_for_user` 表示 Agent 仍需处理或裁决，同组同类事件继续追加证据；监控进程在基础探针连续 3 个完整巡检轮次健康，且相关业务探针至少成功确认一次、真实 `business_failed` 已解除阻塞时，可以将 `detected`、`failed` 或 `waiting_for_user` 自动改为 `recovered_observed`。状态为 `recovered`、`recovered_degraded` 或 `recovered_observed` 后，该类故障再次出现时会新建事件。

`recovered_observed` 是监控进程观察到服务已经恢复后的自动状态，不代表 Agent 已完成 readiness、通信、模型身份和真实 completion 的完整验收。基础探针连续 3 个完整巡检轮次健康，且历史事件中的真实 `business_failed` 已由相关业务探针至少成功确认一次后，，监控进程才可以将 `detected`、`failed` 或 `waiting_for_user` 自动改为 `recovered_observed`，从而释放对应 `recovery_group` 的故障合并状态；后续再次出现故障时会创建新的 incident 并重新通知 Agent。业务探针超时或其他 unknown 结果会保留为证据，但不阻塞这条自动恢复路径。监控进程不会覆盖 Agent 正在处理的 `processing` 事件；Agent 如果需要等待用户裁决，应将事件写为 `waiting_for_user`。`recovered` 仍只保留给 Agent 完成完整验收后的最终状态。

### 4.1 历史相似故障复盘

每次收到新的 incident 后，在决定恢复动作前必须复盘历史故障。复盘范围以当前
`deployment_key` 为边界，优先检查同一 `service` 和 `recovery_group`，再比较故障信号、探针类型、
节点、部署形态、版本和配置。不能只因为两个事件的 summary 或关键词相同，就认定它们是同一个根因；
其他 deployment 的事件不能直接作为本次恢复的依据。

Agent 通过 SSH 读取部署目录下的历史 `events/incident-*.json`，排除当前 `incident_id`，至少检查：

- 历史事件的 `signals`、`probe_results`、`evidence`、受影响服务和故障节点；
- 历史 `diagnosis` 中的 `root_cause_category`、`root_cause`、`evidence` 和不确定项；
- 历史 `recovery` 或 `recovery_plan` 中实际执行的策略、步骤、失败情况和尝试次数；
- 历史 `validation`、最终状态以及恢复后是否再次出现同类故障。

复盘后按以下规则处理：

1. 找到高度相似事件时，先列出历史 incident ID、相似依据、上次实际恢复动作和验收结果；
2. 只有当前拓扑、节点、镜像/版本、启动命令、设备分配和故障证据仍满足历史方案前提时，才可以把历史方案作为候选恢复策略；
3. 历史方案不能替代当前现场复核，不能直接复制上次命令，也不能跳过当前的 readiness、通信、模型身份和真实 completion 验收；
4. 历史方案曾经失败、导致降级、需要用户确认，或当前前提发生变化时，必须重新判断并说明不能直接复用的原因；
5. 没有找到可比的历史事件时，直接按当前证据独立诊断，不需要额外写入“未发现相似事件”的占位内容。

如果找到并参考了相似事件，将复盘结果写入当前事件新格式 `diagnosis.evidence`，至少包含历史
incident ID、相似依据、上次处理结果和本次是否复用。`diagnosis.evidence` 是当前 incident
事件中 `diagnosis` 对象的字段，不是新的文件。历史 incident 只读，不能为了匹配本次故障而修改
历史诊断、恢复记录或验收结果。

## 5. 故障类型和默认策略

下表为故障分类和默认恢复策略，作为 Agent 的决策参考。Agent 必须结合本次事件证据、部署拓扑、镜像行为和当前运行状态判断适用行；证据不足时先补充探测或报告无法确认，检测信号列是复核参考，不是自动匹配规则。

| 故障类型 | 检测信号和确认条件 | 默认恢复策略 | 升级条件 |
|---|---|---|---|
| 进程退出 | 容器或裸机节点上预期 vLLM 进程不存在；PID 启动时间和命令身份不匹配 | 按 deployment_mode 在原容器或原节点按原命令恢复进程 | 反复退出、容器环境损坏或裸机进程启动环境损坏时重建服务 |
| 容器退出或 OOM | 容器状态为 exited、OOM 或非零退出；日志包含启动失败或 OOM | 先在原节点对仍存在且身份未变化的容器执行重启操作，等待进程、readiness、通信和业务验收；启动失败、再次退出、OOM 或容器配置不可信时，再按原镜像、挂载、设备和命令重建容器 | Docker、运行时或设备不可用时迁移节点 |
| readiness 丢失 | 对外 API 端口或服务控制端口连续不可用；进程仍存在 | 隔离入口后重启或重建对应服务 | 真实请求仍失败时恢复进程组或角色组 |
| 业务请求失败、超时或卡死 | 清单配置的最小业务探针连续失败或超时；真实用户流量失败由 Agent 结合负载、日志和真实 completion 复核；超时本身不是服务故障结论 | 先区分暂时性高业务量、探针异常和真实服务故障；高业务量且基础状态健康时记录原因、等待自愈且不重启，只有取得独立服务故障证据后才按原拓扑恢复对应服务 | 负载下降后仍持续失败，或 readiness、进程、NPU、通信、日志异常、服务无请求进展时恢复角色组 |
| 分布式 rank 失效 | rank 数量不完整、通信端口断开、HCCL/TP/DP 错误；只有当前 vLLM-Ascend 版本、镜像和并行模式明确支持安全重加入时，才允许单 rank 恢复 | 默认按角色组恢复；不能只重启一个 rank 后报告成功 | 组重建失败或节点故障时迁移受影响组 |
| KV connector 或 Mooncake 异常 | connector 初始化、注册、KV 获取/发送或远端 engine 查询失败 | 重建受影响的 P/D 角色组或 KV 服务 | P/D 重新注册失败时迁移角色组 |
| Proxy 异常 | Proxy 进程退出、入口端口不可用或后端列表丢失 | 只重建 Proxy，保留健康的 P/D 和 KV 服务 | 真实请求仍失败时重新检查后端组 |
| 网络或 SSH 不可达 | SSH、数据面 IP、通信端口或网卡连续不可达 | 连续确认后隔离故障端点并等待或迁移 | 节点持续不可达时迁移 |
| NPU 或宿主机不健康 | npu-smi 健康异常、设备丢失、驱动或 HCCL 报错；SSH 失败、Docker（容器部署）或 Ascend 运行时不可用或关键目录不可读 | 隔离故障设备或宿主机，不执行自动芯片 reset | 使用已预检的备用节点迁移；无备用节点时按本文件第 5.3 节自主执行降级恢复 |
| 命令、脚本、配置、镜像或模型错误 | 命令参数互斥、脚本缺陷、挂载或端口配置错误、镜像 digest 不一致或模型加载失败 | 能按第 5.1.2 节就地修正时，先修正再恢复 | 正确修正方案无法核实或需要变更用户确认的部署方案时，停止自动重试并报告 |
| 资源耗尽 | OOM 证据、显存/内存分配失败或句柄耗尽的日志报错；资源水位本身无信号，依据后果和日志判定 | 可清理本次残留后按原配置重试一次 | 不得自动缩小并行规模；仍不足则迁移或报告失败 |

同一未解决事件中，同一恢复组、同一故障类型下的同一恢复方案最多自动尝试 2 次。每次尝试都必须在 `recovery` 中记录方案、尝试次数、实际动作和验收结果；第 2 次仍未通过验收，或动作执行后服务从未就绪时，不得继续重复该方案，必须按上表升级到重建、恢复组处理、迁移或其他适用路径。没有有依据且可自主执行的后续方案时，将事件置为 `waiting_for_user` 并报告证据和结论。若先修正了 Agent 生成的命令、脚本或配置，修正后的动作属于新的恢复方案，重新按该方案计数。

Agent 不能因为恢复失败而缩卡、改单机、删除 rank 或修改原拓扑来伪造成功；只有满足第 5.3 节前置判定和执行约束的降级恢复可以改变拓扑，且终态必须为 recovered_degraded。

### 5.1 原地恢复

执行恢复前，Agent 必须通过实机检查同时确认以下条件。

- SSH 可用；`deployment_mode=container` 时必须确认 Docker 可用，`deployment_mode=bare_metal` 时必须确认清单中的宿主机探测和恢复命令可执行；
- NPU 设备健康且身份未改变；
- 容器部署的镜像、挂载以及所有部署形态的模型、端口和网络仍可用；
- 故障不属于持续的节点、网络或 NPU 故障；
- 不改变 TP、DP、PP、EP、rank 和服务拓扑。

#### 5.1.1 可按原配置直接重启或重建

确认已验收的配置和启动命令仍然适用，且故障出在运行中的服务组件时，Agent 按 `deployment_report.json` 和 `commands.log` 记录的镜像、设备、挂载、环境和启动参数重启或重建受影响的服务，再按第 4 章验收。`monitor-manifest.json` 仅提供监控所需的服务与检查命令。

#### 5.1.2 需先修正再恢复

确认命令、脚本或配置本身有误时，先根据用户给定的部署要求、已验收的部署记录或实机复核确定修正内容。Agent 可以在原部署约束内自行修正本次部署中由其编写或生成的错误项，或还原已验收的配置。无法核实正确修法，或者修正需要改变用户指定的值或部署约束时，保留证据并置为 `waiting_for_user`。确认第三方软件缺陷时按第 5.4 节处理。

- 仅影响监控时，复跑并验证受影响的检查。修改监控清单或常驻监控脚本后，重启对应的监控单元并确认探测正常。
- 影响推理服务时，在原节点用已验证的方式使修正生效。必要时重启或重建受影响的服务或恢复组，并按第 4 章验收。

将修正内容和验证结果写入事件。若修正改变服务启动命令或部署配置，验收后更新 `deployment_report.json`，将实际执行的修正命令逐字追加到 `commands.log`，并按第 3.3 节同步监控清单。后续恢复使用验收通过的修正记录。

### 5.2 备用节点迁移

执行备用节点迁移前，Agent 必须通过实机检查确认存在以下至少一种情况：

- NPU 健康持续异常；
- 宿主机或关键网络持续不可达；
- Docker（容器部署）或 Ascend 运行时损坏；
- 同一恢复范围多次失败；
- 原节点无法提供原拓扑所需设备。

备用节点必须在部署前或接入已有部署时通过 SSH、部署形态对应的执行链路、容器部署的镜像 digest、Ascend 挂载、NPU 型号和数量、网络、模型路径、端口、日志目录和设备占用检查。

迁移后重新确认通信 IP、网卡、设备列表、rank 地址、Proxy 后端、KV 端口和 Mooncake 地址。模型、镜像、并行规模和服务角色保持不变。

### 5.3 降级恢复

降级恢复是硬件故障持续、且无预检备用节点和空闲健康卡时，通过缩小并行规模维持部分服务能力的最后恢复手段，由 Agent 自主执行：满足前置判定时推导并执行降级命令，重试超限后停止尝试并上报用户。

触发条件（须全部满足）：

- 硬件故障持续存在，原地恢复前置条件不满足；
- 无预检过的备用节点，无同节点空闲健康卡；
- 部署形态存在可丢弃的完整并行组。

前置判定：

- 形态合法性：只允许丢弃完整 DP 组或完整 PD 角色 worker；
- 组完整性：故障卡所在组整体丢弃，保留组全部卡健康（按卡位 NPU 探测复核）；
- 剩余形态构成完整模型副本或完整服务链路。

执行约束：

- 降级命令只能从 deployment_report.json 和 commands.log 中逐字记录的部署命令与部署事实推导，禁止凭记忆或猜测补参数；
- 降级命令相对原命令的每处变更（并行参数、设备列表、端口、Proxy 后端列表等）记录在事件文件中；
- 每次执行前清理上次失败残留，执行后通过完整验收：readiness、通信、入口真实 completion 和模型身份；
- 降级命令最多尝试 2 次，超限后停止尝试，事件状态置为 waiting_for_user 并上报用户。

成功降级后，Agent 必须完成：

- 将事件终态改为 recovered_degraded，禁止使用 recovered；
- 降级命令逐字追加到 commands.log，作为该降级形态后续恢复的重放命令；
- 按本文件第 3 章的清单变更与安全边界重新生成 monitor-manifest.json，并重启 systemd 监控单元；
- 部署报告记录原拓扑、降级拓扑和容量预期，并通知用户：硬件修复后按原始部署命令恢复原拓扑，重新走部署验收并重新生成清单。

### 5.4 软件缺陷的处理

诊断结论指向第三方软件缺陷（vLLM-Ascend、CANN、驱动或依赖组件的缺陷，排除配置、资源和硬件原因）时：

- 满足第 5.1 节的原地恢复条件时，先重启服务并验收。
- 重启验收结束后立即检索社区已有的对应 issue、修复版本、补丁或可行绕过方案。无法执行重启时直接检索。检索范围包括 vLLM-Ascend 与 CANN 的 issue 跟踪、版本发布说明和社区讨论。
- 检索结论写入 `diagnosis`，并向用户报告：对应的 issue 或缺陷报告、可用的修复或绕过方案、建议的处理路径；
- 是否应用修复由用户裁决：应用补丁、升级版本或调整参数属于部署变更，按部署流程重新部署并按第 3.3 节重新生成清单；Agent 不在恢复动作内直接修改软件或其参数；

## 6. 用户主动停止

用户直接向当前 Pi Agent 发出停止请求。Agent：

1. 停止对应的 systemd 监控单元，禁止监控进程自动拉起；
2. 读取 monitor-state.json；
3. 校验 deployment_key、清单路径、PID、PGID、启动时间和命令摘要；
4. 精确停止监控进程；
5. 按逆依赖顺序通过 SSH 停止服务；
6. 验证所有服务已停止，并验证容器部署的容器已停止。

不使用宽范围 pkill、kill -9 或端口占用者推断进程归属。

## 7. 会话恢复

Pi会话崩溃或异常退出后，新开启的会话中用户要求恢复某部署的故障监控时：

1. 从用户处确认控制宿主机 SSH 目标和部署目录；
2. 通过 SSH 读取 monitor-state.json 和 monitor-manifest.json，确认 deployment_key 与清单路径；确认 systemd 监控单元仍在运行，已停止时按第 2 章重新启动；
3. 调用 Pi Extension 的 vllm_fault_register_deployment 将 deployment_key 重新登记到当前会话，并从控制宿主机侧请求 agent_notify 端点的 /health 确认 deployment_keys 已包含该 key；
4. 等待监控在下一个重试周期内把未送达的事件推送进当前会话；
5. 通过 SSH 对账 events/ 目录中全部未解决事件（status 为 detected、processing、waiting_for_user 或 failed），与已推送事件按 incident_id 去重：detected/processing 逐个按第 4 章流程处理；waiting_for_user/failed 只向用户提示存在待裁决或已放弃的事件，不重复进入恢复流程；
6. 无未解决事件时向用户报告当前监控状态干净。
