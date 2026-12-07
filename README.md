# 实训项目一：Redis + MySQL 聊天室
> 技术栈：Python Flask + MySQL8.0 + Redis
> 架构：Cache-Aside 旁路缓存、热冷分层，MySQL 作为权威持久库，Redis 做热消息缓存

## 功能清单
1. 昵称登录（Redis SADD 原子抢占，防止并发重名）
2. 会话维持，30 分钟会话超时
3. 消息发送 + 120s 重复消息限流
4. 热消息窗口（最多保存 200 条）
5. 异步归档，消息落库 MySQL
6. 历史消息分页查询
7. Redis 重建脚本、对账校验脚本
8. 在线用户心跳管理

## 运行步骤
1. 启动 MySQL、Redis 服务
2. 导入 sql/init.sql 初始化表
3. 创建 .env，填写数据库配置
4. 激活虚拟环境，安装依赖
5. 启动 flask 服务，启动归档 worker

## 目录说明
- src/：后端源码
- sql/：数据库初始化脚本
- docs/：架构说明文档
