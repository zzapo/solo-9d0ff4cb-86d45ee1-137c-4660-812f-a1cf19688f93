# 探伤台主程序 / 封包诊断 API

本目录包含一套可复现的本地探伤台样例（Linux ELF 主程序 + 后台封包程序）以及一个零依赖的
诊断 HTTP API，用于定位“封包未完成时停掉主程序、同端口重拉报占用、新连接能连上却无响应”这一类
监听套接字被后台进程继承的问题。

## 组成

| 路径 | 说明 |
| --- | --- |
| `src/tn_main.c` | 探伤台主程序样例。监听固定本地 TCP 端口，收单后回一行 `ACK <单号>`，再拉起后台封包程序。 |
| `src/tn_packer.c` | 后台封包程序样例。归档订单；可“暂住”（holding）不退出。 |
| `diag/server.py` | 诊断 API（Python 标准库，无第三方依赖）。 |
| `diag/tnctl.py` | 诊断 API 命令行客户端。 |
| `tests/test_diag.py` | 端到端测试：拉起诊断服务并跑通原样/隔离两条验收场景。 |
| `Dockerfile` / `docker-compose.yml` | 容器化与 Compose 启动。 |

构建样例程序：

```bash
make all          # 生成 bin/tn_main、bin/tn_packer（ELF 64-bit x86-64）
make test         # 端到端测试
```

## 两种模式

主程序通过 `TN_MODE` 选择拉起封包时的描述符继承策略，这正是问题根因所在：

- `raw`（原样）：主程序在 `fork/exec` 封包程序时，把**监听套接字**和**已接受的订单连接**一并交给
  封包程序，随后才关闭自己的副本。只要封包暂住不退出，端口就一直被占用（重拉 `bind()` 报
  `EADDRINUSE`/errno 98），订单连接也收不到 EOF；新连接能连上（内核接受队列仍在），但没有任何进程
  去 `accept`，因此读超时。
- `isolated`（隔离）：继承的描述符标记为 close-on-exec，封包程序只拿到自己的业务参数。主程序
  `close()` 后订单连接立即 EOF，主程序退出后端口立即可用。

## 快速启动

### 本地

```bash
make all
TN_STATE_DIR=/tmp/tn-diag-state \
DIAG_MAIN_BIN=$PWD/bin/tn_main \
DIAG_PACKER_BIN=$PWD/bin/tn_packer \
python3 diag/server.py          # 默认监听 0.0.0.0:18080
```

另开终端使用命令行客户端（`--url`/`--compact` 等全局参数需放在子命令之前）：

```bash
python3 diag/tnctl.py --url http://127.0.0.1:18080 health
python3 diag/tnctl.py --url http://127.0.0.1:18080 scenario raw        # 一键跑通原样场景
python3 diag/tnctl.py --url http://127.0.0.1:18080 scenario isolated   # 一键跑通隔离场景
python3 diag/tnctl.py --url http://127.0.0.1:18080 diag                # 诊断快照
```

也可以直接运行验收脚本（对已有服务执行两条场景并打印断言）：

```bash
scripts/verify.sh http://127.0.0.1:18080
```

### Docker Compose

```bash
docker compose up --build
curl -s localhost:18080/health
curl -s -X POST localhost:18080/scenario/raw
curl -s -X POST localhost:18080/scenario/isolated
docker compose down -v
```

容器内使用真实 PID 命名空间与可写状态卷；主程序固定监听 `127.0.0.1:21101`（容器内网），
仅 API 端口 `18080` 对外发布。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DIAG_API_HOST` / `DIAG_API_PORT` | `0.0.0.0` / `18080` | 诊断 API 监听地址 |
| `DIAG_TARGET_PORT` / `TN_PORT` | `21101` | 主程序固定监听端口 |
| `TN_HOST` | `127.0.0.1` | 主程序监听地址 |
| `TN_STATE_DIR` | `/tmp/tn-diag-state`（容器内 `/var/lib/tn-diag`） | 状态目录（packers/release/archive） |
| `TN_ARCHIVE_DIR` | `<state>/archive` | 归档目录 |
| `DIAG_MAIN_BIN` / `DIAG_PACKER_BIN` | `bin/tn_main` / `bin/tn_packer` | 样例程序路径 |
| `DIAG_DEFAULT_MODE` / `DIAG_DEFAULT_HOLD` | `raw` / `0` | 默认模式与默认暂住 |

诊断服务读取 `/proc/<pid>/fd` 与 `/proc/net/tcp{,6}` 来判断“谁持有监听端口”，因此需要能查看
同用户进程的 `/proc`。容器内主程序与诊断服务同用户，天然满足。

## API

所有响应均为 JSON，失败时返回 `{"ok": false, "error": ..., "detail": ...}` 并带对应 HTTP 状态码。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/config` | 查看当前模式/端口/路径 |
| POST | `/config` | `{mode?, hold?}` 设置默认模式与暂住 |
| POST | `/main/start` | `{mode?, hold?}` 启动主程序，等待 `READY`；端口占用时返回 409 与 `errno:98` |
| POST | `/main/stop` | `{signal?}` 停止主程序（默认 `TERM`） |
| GET | `/main` | 主程序运行记录、已退出主程序号、失败启动号 |
| POST | `/order` | `{order, a, b}` 经 TCP 提交单号与两个整数，返回 `ACK <单号>` 行；连接保持打开 |
| POST | `/conn/read` | `{order 或 conn_id, timeout}` 读取该订单连接：`data`/`timeout`/`eof`/`reset` |
| POST | `/conn/close` | 关闭订单连接 |
| POST | `/probe/open` | 新开 TCP 探测连接（模拟“新连接能连上”） |
| POST | `/probe/read` | `{timeout}` 读取探测连接 |
| POST | `/probe/close` | 关闭探测连接 |
| GET | `/diag` | 诊断快照：监听 inode、已退出主程序号、持有监听端口的封包号与描述符 |
| GET | `/packers` | 封包进程及描述符明细 |
| POST | `/packers/release` | `{order 或 pid 或 all}` 放行封包（写放行标记并等待退出） |
| GET | `/archive` | 归档及按单号合计 |
| POST | `/reset` | 停止主程序/封包、清理连接与状态 |
| POST | `/scenario/raw` | 自动跑通原样验收场景，返回断言清单 |
| POST | `/scenario/isolated` | 自动跑通隔离验收场景，返回断言清单 |
| GET | `/scenario/last` | 最近一次场景结果 |

## 原样场景（`scenario/raw`）验证记录

以下为实际运行输出（PID 等会随运行变化）：

1. 原样模式提交 B01（12、18），回 `ACK B01`；暂住期间读订单连接 → `timeout`（收不到 EOF）。
2. 停掉主程序后同端口重拉 → `bind_failed`，`errno 98`（EADDRINUSE），新拉起的主程序进程随即退出。
3. `/diag` 列出：
   - `exited_main_pids`: `[967, 985]`（已退出的主程序号；985 为重拉失败的新主程序）
   - `port_holder_pids`: `[974]`，即封包进程号；
   - 该封包 `descriptor_numbers: [3]`（监听套接字描述符），另有订单连接描述符 4。
4. 新开 TCP 探测 → `connected: true`，读取 `timeout`。
5. 放行该封包，进程退出后：
   - 探测读 → `reset`（连接重置）；
   - 原 B01 订单连接 → `eof`；
   - 归档合计 B01 = 30。

对应诊断快照片段：

```json
{
  "exited_main_pids": [967, 985],
  "failed_start_pids": [985],
  "listener": {"inodes": [181607361], "count": 1},
  "port_holder_pids": [974],
  "port_holders": [{
    "pid": 974,
    "order": "B01",
    "state": "held",
    "holds_listener": true,
    "descriptor_numbers": [3],
    "fds": [{"fd": 3, "kind": "listener", "inode": 181607361,
             "target": "socket:[181607361]"}]
  }]
}
```

## 隔离场景（`scenario/isolated`）验证记录

1. 隔离模式提交 B01（12、18）→ 立即读到 `ACK B01` 行与 `eof`。
2. 暂住期间不终止封包进程，停掉首个主程序后同端口立即拉起新主程序（PID 不同）。
3. 新主程序收妥 B02（25、15）→ `ACK B02` 与 `eof`。
4. `/diag` 显示两个暂住封包均在运行，但 `port_holder_pids` 为空（不持有监听端口）。
5. 放行后两单归档合计：B01 = 30，B02 = 40。

## 手工复现（curl）

```bash
# 原样模式
curl -s -X POST localhost:18080/config -H 'Content-Type: application/json' \
     -d '{"mode":"raw","hold":true}'
curl -s -X POST localhost:18080/main/start -H 'Content-Type: application/json' -d '{}'
curl -s -X POST localhost:18080/order -H 'Content-Type: application/json' \
     -d '{"order":"B01","a":12,"b":18}'
curl -s -X POST localhost:18080/conn/read -H 'Content-Type: application/json' \
     -d '{"order":"B01","timeout":2}'            # => timeout
curl -s -X POST localhost:18080/main/stop
curl -s -X POST localhost:18080/main/start -H 'Content-Type: application/json' -d '{}'
                                                 # => 409 bind_failed, errno 98
curl -s localhost:18080/diag                     # 看 exited_main_pids / port_holders
curl -s -X POST localhost:18080/probe/open
curl -s -X POST localhost:18080/probe/read -H 'Content-Type: application/json' -d '{"timeout":2}'
curl -s -X POST localhost:18080/packers/release -H 'Content-Type: application/json' \
     -d '{"order":"B01"}'
curl -s -X POST localhost:18080/probe/read -H 'Content-Type: application/json' -d '{"timeout":2}'
                                                 # => reset
curl -s -X POST localhost:18080/conn/read -H 'Content-Type: application/json' \
     -d '{"order":"B01","timeout":2}'            # => eof
curl -s localhost:18080/archive                  # B01 total 30
```

## 注意

- 诊断服务维护的是“本次服务进程”内的连接与主程序记录；`/reset` 会清理状态目录与子进程。
- 封包放行通过写 `<state>/release/{order-<单号>|pid-<进程号>}` 标记并轮询等待退出，不会在暂住期间
  终止封包进程。
- 原样模式依赖操作系统“监听套接字可被多个进程共享”的语义；隔离模式通过 close-on-exec 从根上
  避免端口与订单连接被后台进程持有。
