# 邻炉共享·面包余量预约到点

社区 5 家面包房的志愿者按品类、距离和领取班次发布余量。停电闭店和临时志愿者缺岗会撤销窗口，接线员需即时迁移已预约的领取人。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `MP-01`。异常样例命令报告结构化输入错误。

## 检索与排序

命中窗口同时返回 `distance_km`（6 位小数公里）和 `distance_m`（2 位小数米），几十厘米的差异
也能看清。结果严格按真实距离排序，距离完全相等才按窗口 id 决断；开门时间不参与排序，后开门
的更近窗口不会被排到远处窗口之后。每代发布构建一次不可变目录并在进程内缓存，3 万个窗口、
每批 200 次查询的批量检索第 95 百分位耗时控制在 60 毫秒以内（见 `tests/test_performance.py`）。

## 多核服务

`python3 -m app serve --seed --workers 4` 采用 prefork：父进程绑定端口后 fork 出 4 个 worker，
各自持有不可变目录并共享监听套接字，查询真正并行；闭店、预约等改动经 SQLite WAL 串行写入，
单次查询始终完整落在某一版发布上。worker 数也可用环境变量 `CATALOG_HTTP_WORKERS` 控制。

## 业务流程

- 15:30 读取合作门店口径，确认日末面包按批次领用。
- 16:00 以位置、面包类型和可到时段查询，查看三路召回来源。
- 16:05 为家庭 HN-18 预约两份当天面包并返回窗口编号。
- 16:15 收到西街站 18:00 前临时闭店通知，在线检索立即隐藏该窗口。
- 16:18 在附近窗口有效空量内迁移已预约件数，原预约号码保留。
- 16:30 志愿者把新窗口、地址与预约号一次发给领取人。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
