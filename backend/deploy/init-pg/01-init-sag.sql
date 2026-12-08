-- IMTask + SAG 一体化交付 PostgreSQL 初始化脚本
-- 分别确保 sag_meta（SAG 元数据库）与 sag_engine（SAG 引擎关系/向量库）存在，
-- 并切入两个库各自启用 pgvector 扩展。
SELECT 'CREATE DATABASE sag_meta'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'sag_meta')\gexec

SELECT 'CREATE DATABASE sag_engine'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'sag_engine')\gexec

\c sag_meta
CREATE EXTENSION IF NOT EXISTS vector;

\c sag_engine
CREATE EXTENSION IF NOT EXISTS vector;
