> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 戏服修补辅料检索

剧场服装修复师处理戏服辅料修补领料单，从本地业务登记册得到符合针法与入库规格的可领辅料批。按工坊与制作工法选俗名，保留改写前字位；同轴入库批按色差和应领长度排序。

## 本地操作

Python 3.11 标准库即可运行。命令输出 JSON。首次使用可以先跑包含一次状态变更的完整流程。

```sh
export PYTHONPATH=src
python3 -m wardrobetrim demo --dirty
python3 -m unittest discover -s tests -v
```

`demo` 使用独立临时库。`--dirty` 接收无效条目、发布有效增量并重新读库，返回两次查询、变更单和旧回执结果。日常使用可保留状态并逐条提交。

```sh
python3 -m wardrobetrim seed
python3 -m wardrobetrim find-trim --file sample_data/request.json --use-sample-reader
python3 -m wardrobetrim editions
```

## HTTP 服务

```sh
docker compose up --build -d
curl -fsS http://127.0.0.1:18200/healthz
curl -fsS http://127.0.0.1:18200/routes
docker compose exec -T app python3 -m wardrobetrim demo --dirty
docker compose exec -T app python3 -m unittest discover -s tests -v
docker compose down
```

`POST /api/find-trim` 接收与 CLI 相同的查询 JSON。`/api/receipt/{id}` 回读证据。Compose 的 `register` 卷保留登记册与回执。变更动作、输入约束和访问凭据说明见 [接口与运行数据](docs/SPEC.md)。

## 并发领料与撤签

多张领料单可同时走 `find-trim` 入口。取料签在签发事务内占用布卷，可领余量按 `stock_cm − sealed_cm − 有效签占用` 实时计算，并发累计占用不会超出余量。同一 `id` 重试沿用原取料签，不重复占料。`filters` 可带 `layup`（合排件数）与 `urgent`（主戏急单）；急单优先同缸大卷整卷方案，零星单保留唯一可用卷。

```sh
python3 -m wardrobetrim release <取料签id> --use-sample-reader
# HTTP：POST /api/receipt/{id}/release（幂等，仅本人可撤）
```

撤签后占用立即释放，布卷补录走 catalog 变更通道，两者都会即时反映到下一次寻料的召回与排位。响应中的 `capacity_view`、`reservation`、`scheduling` 分别给出实时余量、本签占用明细与排位裁决。
