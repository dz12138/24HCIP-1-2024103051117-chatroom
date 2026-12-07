-- 实训项目一：Redis + MySQL 聊天室
-- 说明：MySQL 为权威持久层，Redis 为可重建的实时缓存层
-- 执行方式：mysql -u root -p < sql/init.sql

CREATE DATABASE IF NOT EXISTS chat_room DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
USE chat_room;

-- 账号表：昵称唯一性的最终裁决方
CREATE TABLE IF NOT EXISTS `account` (
  `id` INT PRIMARY KEY AUTO_INCREMENT,
  `nickname` VARCHAR(32) NOT NULL COMMENT '昵称，1-32 字符',
  `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '注册时间',
  `last_login_time` DATETIME NULL COMMENT '最近登录时间',
  `status` TINYINT NOT NULL DEFAULT 1 COMMENT '1 正常，0 禁用',
  UNIQUE KEY `uk_nickname` (`nickname`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='账号表';

-- 消息表：幂等键唯一，保证重复归档被丢弃
CREATE TABLE IF NOT EXISTS `message` (
  `id` BIGINT PRIMARY KEY AUTO_INCREMENT,
  `msg_id` CHAR(32) NOT NULL COMMENT '幂等键，与 Redis 消息体共用',
  `nickname` VARCHAR(32) NOT NULL COMMENT '昵称（冗余，读历史无需关联账号表）',
  `seq` BIGINT NOT NULL COMMENT '该昵称的发送序号，从 1 递增',
  `content` VARCHAR(500) NOT NULL COMMENT '消息内容，单条不超过 500 字',
  `send_time` DATETIME NOT NULL COMMENT '发送时间',
  UNIQUE KEY `uk_msg_id` (`msg_id`),
  KEY `idx_send_time` (`send_time`),
  KEY `idx_nickname_seq` (`nickname`, `seq`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='消息表';

-- 审计表：登录/登出流水
CREATE TABLE IF NOT EXISTS `audit_log` (
  `id` BIGINT PRIMARY KEY AUTO_INCREMENT,
  `nickname` VARCHAR(32) NOT NULL,
  `action` VARCHAR(16) NOT NULL COMMENT 'login / logout',
  `ip` VARCHAR(45) NOT NULL COMMENT '来源 IP，兼容 IPv6',
  `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY `idx_nickname_time` (`nickname`, `create_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='登录审计表';
