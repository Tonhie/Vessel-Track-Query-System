# 船舶轨迹查询系统 · Vessel Track Query System

数据库课程设计。面向历史 AIS 轨迹数据的查询与管理平台，围绕“船舶 × 时间 × 空间”检索并重建航迹。

- **数据层**：PostgreSQL 16 + PostGIS 3，18 张表；轨迹点按月分区，GiST / BRIN / B-tree 索引，行级安全（RLS）按角色辖区过滤
- **服务层**：FastAPI（登录鉴权、轨迹查询、两级区域查询、导入与批次回滚、审计日志）
- **展示层**：Vue 3 + Leaflet，离线矢量海图，轨迹回放、区域框选、异常事件

## 目录

| 路径 | 内容 |
|---|---|
| `backend/sql/` | 建表、库内逻辑（触发器、RLS、轨迹段 / 航次 / 事件过程）、种子数据 |
| `backend/app/` | FastAPI 应用与 CSV 导入器 |
| `backend/scripts/` | `init_db.py` 一键建库导数；`gen_ais.py` AIS 模拟器；`build_land.py` 底图生成 |
| `frontend/` | 前端页面（依赖已放在 `vendor/`，无需联网构建） |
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

> 注：PostgreSQL 16 起 `SYSTEM_USER` 为保留字，故系统用户表命名为 `sys_user`。
