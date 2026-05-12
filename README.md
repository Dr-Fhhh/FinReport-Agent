# FinReport Agent

面向 A 股上市公司财报场景的 Agent 项目，支持财报下载、PDF 解析、指标入库、文本检索、财务问答、计算和图表生成。

## 功能

- 下载上市公司财报
- 解析 PDF 并构建本地索引
- 查询结构化财务指标
- 基于财报原文进行问答与分析
- 进行派生指标计算并生成图表

## 使用前说明

- 仓库默认不附带业务数据库、日志、向量库、财报文件或本地模型权重
- PDF 解析依赖你自己的 MinerU 服务配置
- LLM 接入方式默认使用 OpenAI-compatible API
- 财报下载默认请求巨潮资讯公开披露接口；使用前请自行确认平台条款与合规要求
- 公司映射表需要通过 Tushare 接口在本地生成

## 安装

### 后端

```bash
cd backend
python -m venv .venv
.venv\\Scripts\\activate
pip install -r requirements.txt
python database/init_sqlite.py
```

复制环境变量模板：

- Windows PowerShell：`Copy-Item env.example .env`
- macOS / Linux：`cp env.example .env`

至少配置以下变量：

- `OPENAI_API_KEY`
- `OPENAI_BASE_URL`
- `DEFAULT_MODEL`
- `EMBEDDING_MODEL_PATH`

处理 PDF需要配置：

- `MINERU_API_TOKEN`
- `MINERU_BASE_URL`

运行前需要本地生成公司映射表，需要配置：

- `TUSHARE_TOKEN`

### 前端

```bash
cd frontend
npm install
npm run dev
```

## 初始化数据库

初始化空数据库：

```bash
cd backend
python database/init_sqlite.py
```

基于 Tushare 在本地生成公司映射表：

```bash
cd backend
python database/build_mapping.py --source tushare
```

## 启动

启动后端：

```bash
cd backend
uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

启动前端：

```bash
cd frontend
npm run dev
```

## 数据重置

保留公司映射表，清空运行时数据：

```bash
cd backend
python database/reset_data.py --yes
```

## 免责声明

本项目仅用于研究、学习与工程实践展示，不构成任何投资建议。模型输出和解析结果可能存在错误，涉及真实财务结论时请自行核验。
