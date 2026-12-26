<p align="center">
  <img src="docs/images/poster.jpg" alt="船舶轨迹查询系统海报" width="100%">
</p>

# 船舶轨迹查询系统 · Vessel Track Query System

数据库课程设计。面向历史 AIS 轨迹数据的查询与管理平台，围绕“船舶 × 时间 × 空间”检索并重建航迹。

- **数据层**：PostgreSQL 16 + PostGIS 3，18 张表；轨迹点按月分区，GiST / BRIN / B-tree 索引，行级安全（RLS）按角色辖区过滤
- **服务层**：FastAPI（登录鉴权、轨迹查询、两级区域查询、导入与批次回滚、审计日志）
- **展示层**：Vue 3 + Leaflet，离线矢量海图，轨迹回放、区域框选、异常事件

[功能预览](#功能预览) · [系统设计](#系统设计) · [目录](#目录) · [运行](#运行)

## 功能预览

选定船舶和时间窗，重建航迹并给出航程、航速和航次：

![轨迹查询演示](docs/images/demo.gif)

| 海上态势 | 区域查询 |
|---|---|
| ![海上态势](docs/images/overview.jpg) | ![区域查询](docs/images/region.jpg) |
| 任意时刻的全部船位、船型构成和每日入库量 | 矩形、多边形、半径或预置海域，可同时返回执行计划 |

## 系统设计

数据的正确性和可见范围由数据库保证，应用层负责鉴权和转发。

![三层架构](docs/images/architecture.png)

### 数据模型

以轨迹点为中心，共 18 张表。轨迹点与海域之间不建外键，归属按坐标现算；品红粗框是在最初 14 张表之上新增的 4 张。

![ER 图](docs/images/er.png)

### 入库清洗

CSV 先按文本读入暂存表，类型转换、分类、时序检查和去重都由 SQL 在数据库内完成。429,006 行 = 入库 426,287 + 拒绝 1,388 + 重复 1,331，每个批次可整批回滚。

![入库流程](docs/images/import.png)

### 两级区域查询

先用轨迹段的包围盒排除无关船舶，再对候选船逐点精确判断。与直接逐点查询相比，16 组测试中 15 组更快（1.6–34.6 倍）；例外是东海 20 天这类大范围、长时段的查询，会略慢（202.2 ms 对 183.7 ms）。

![两级区域查询](docs/images/query.png)

### 行级安全

辖区条件由数据库策略自动附加。同一条 SQL 查询 11 月 16 日的轨迹点，系统管理员得到 20,312 点，海事监管 10,782 点，港口管理 4,492 点。

![行级安全](docs/images/rls.png)

## 目录

| 路径 | 内容 |
|---|---|
| `backend/sql/` | 建表、库内逻辑（触发器、RLS、轨迹段 / 航次 / 事件过程）、种子数据 |
| `backend/app/` | FastAPI 应用与 CSV 导入器 |
| `backend/scripts/` | `init_db.py` 一键建库导数；`gen_ais.py` AIS 模拟器；`build_land.py` 底图生成 |
| `frontend/` | 前端页面（依赖已放在 `vendor/`，无需联网构建） |
| `docs/images/` | 海报、界面截图与设计图 |
| `data/` | 模拟 AIS 轨迹数据（60 艘船 · 21 天 · 约 43 万行，含故意混入的脏数据） |

## 运行

1. 安装 PostgreSQL 16 并加装 PostGIS 3；`runtime/` 中的便携版未随仓库提交。数据库默认连接 `127.0.0.1:5433`，可用环境变量 `VTQS_PG_HOST` / `VTQS_PG_PORT` 修改
2. `pip install fastapi "uvicorn[standard]" "psycopg[binary,pool]" pyjwt python-multipart`
3. 建库并导入数据（默认保留最后一天不导入，留给页面现场演示）：
   ```
   python backend/scripts/init_db.py
   ```
4. 启动服务并访问 http://127.0.0.1:8000：
   ```
   python -m uvicorn app.main:app --app-dir backend --port 8000
   ```

演示账号（口令均为 `vtqs2026`）：`admin` 系统管理员、`msa` 海事监管（辖区：东海）、`port` 港口管理（辖区：长江口、舟山）、`analyst` 航运分析。

> 船舶与轨迹均为程序生成的模拟数据，不对应真实船舶动态。
>
> 注：PostgreSQL 16 起 `SYSTEM_USER` 为保留字，故系统用户表命名为 `sys_user`。
