-- DAMAR BOT HOSTING schema (PostgreSQL).
-- The API creates these tables automatically on first boot and adds new
-- nullable columns to existing installs; this file is for manual setup.

CREATE TABLE audit_logs (
	id SERIAL NOT NULL, 
	actor_id VARCHAR(36), 
	action VARCHAR(64) NOT NULL, 
	target_type VARCHAR(32) NOT NULL, 
	target_id VARCHAR(64) NOT NULL, 
	detail TEXT NOT NULL, 
	ip VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);
CREATE INDEX ix_audit_logs_actor_id ON audit_logs (actor_id);

CREATE TABLE plans (
	id VARCHAR(36) NOT NULL, 
	code VARCHAR(32) NOT NULL, 
	name_ar VARCHAR(80) NOT NULL, 
	name_en VARCHAR(80) NOT NULL, 
	description_ar TEXT NOT NULL, 
	price_cents INTEGER NOT NULL, 
	currency VARCHAR(8) NOT NULL, 
	duration_days INTEGER, 
	max_bots INTEGER NOT NULL, 
	max_ram_mb INTEGER NOT NULL, 
	max_cpu FLOAT NOT NULL, 
	max_storage_mb INTEGER NOT NULL, 
	allowed_languages JSON NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	sort_order INTEGER NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_plans_code ON plans (code);

CREATE TABLE users (
	id VARCHAR(36) NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	username VARCHAR(40) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	google_sub VARCHAR(255), 
	display_name VARCHAR(80) NOT NULL, 
	avatar_path VARCHAR(255), 
	role VARCHAR(16) NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	is_banned BOOLEAN NOT NULL, 
	ban_reason VARCHAR(255) NOT NULL, 
	locale VARCHAR(8) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	last_login_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	UNIQUE (google_sub)
);
CREATE UNIQUE INDEX ix_users_username ON users (username);
CREATE UNIQUE INDEX ix_users_email ON users (email);

CREATE TABLE activation_codes (
	id VARCHAR(36) NOT NULL, 
	code VARCHAR(64) NOT NULL, 
	plan_id VARCHAR(36) NOT NULL, 
	duration_days INTEGER, 
	max_uses INTEGER NOT NULL, 
	used_count INTEGER NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE, 
	is_active BOOLEAN NOT NULL, 
	created_by VARCHAR(36), 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(plan_id) REFERENCES plans (id)
);
CREATE UNIQUE INDEX ix_activation_codes_code ON activation_codes (code);
CREATE INDEX ix_activation_codes_plan_id ON activation_codes (plan_id);

CREATE TABLE activity_logs (
	id SERIAL NOT NULL, 
	user_id VARCHAR(36), 
	action VARCHAR(64) NOT NULL, 
	detail TEXT NOT NULL, 
	ip VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE SET NULL
);
CREATE INDEX ix_activity_logs_user_id ON activity_logs (user_id);

CREATE TABLE bots (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	name VARCHAR(80) NOT NULL, 
	language VARCHAR(16) NOT NULL, 
	entrypoint VARCHAR(255) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	status_message VARCHAR(500) NOT NULL, 
	container_id VARCHAR(64), 
	container_name VARCHAR(80) NOT NULL, 
	image_tag VARCHAR(120) NOT NULL, 
	network_name VARCHAR(80) NOT NULL, 
	memory_limit_mb INTEGER NOT NULL, 
	cpu_limit FLOAT NOT NULL, 
	storage_bytes INTEGER NOT NULL, 
	archive_key VARCHAR(255) NOT NULL, 
	env_vars JSON NOT NULL, 
	auto_restart BOOLEAN NOT NULL, 
	restart_count INTEGER NOT NULL, 
	last_error TEXT NOT NULL, 
	scan_findings JSON NOT NULL, 
	deploy_generation INTEGER NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	deployed_at TIMESTAMP WITHOUT TIME ZONE, 
	stopped_at TIMESTAMP WITHOUT TIME ZONE, 
	restarting_since TIMESTAMP WITHOUT TIME ZONE, 
	desired_running BOOLEAN DEFAULT FALSE NOT NULL, 
	consecutive_failures INTEGER DEFAULT 0 NOT NULL, 
	last_started_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE INDEX ix_bots_user_status ON bots (user_id, status);
CREATE INDEX ix_bots_user_id ON bots (user_id);

CREATE TABLE bot_bundles (
	bot_id VARCHAR(36) NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	content BYTEA NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (bot_id), 
	FOREIGN KEY(bot_id) REFERENCES bots (id) ON DELETE CASCADE
);

CREATE TABLE password_reset_tokens (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	used_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE INDEX ix_password_reset_tokens_token_hash ON password_reset_tokens (token_hash);
CREATE INDEX ix_password_reset_tokens_user_id ON password_reset_tokens (user_id);

CREATE TABLE refresh_tokens (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	jti VARCHAR(64) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	user_agent VARCHAR(255) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	revoked_at TIMESTAMP WITHOUT TIME ZONE, 
	replaced_by VARCHAR(64), 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX ix_refresh_tokens_jti ON refresh_tokens (jti);
CREATE INDEX ix_refresh_tokens_user_id ON refresh_tokens (user_id);

CREATE TABLE subscriptions (
	id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	plan_id VARCHAR(36) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	source VARCHAR(24) NOT NULL, 
	starts_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	ends_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	notes VARCHAR(255) NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	FOREIGN KEY(plan_id) REFERENCES plans (id)
);
CREATE INDEX ix_subscriptions_plan_id ON subscriptions (plan_id);
CREATE INDEX ix_subscriptions_user_id ON subscriptions (user_id);

CREATE TABLE activation_code_redemptions (
	id VARCHAR(36) NOT NULL, 
	code_id VARCHAR(36) NOT NULL, 
	user_id VARCHAR(36) NOT NULL, 
	redeemed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_code_user UNIQUE (code_id, user_id), 
	FOREIGN KEY(code_id) REFERENCES activation_codes (id) ON DELETE CASCADE, 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE INDEX ix_activation_code_redemptions_code_id ON activation_code_redemptions (code_id);
CREATE INDEX ix_activation_code_redemptions_user_id ON activation_code_redemptions (user_id);

CREATE TABLE bot_logs (
	id SERIAL NOT NULL, 
	bot_id VARCHAR(36) NOT NULL, 
	ts TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	stream VARCHAR(10) NOT NULL, 
	message TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(bot_id) REFERENCES bots (id) ON DELETE CASCADE
);
CREATE INDEX ix_bot_logs_bot_ts ON bot_logs (bot_id, id);
CREATE INDEX ix_bot_logs_bot_id ON bot_logs (bot_id);

-- Which instance runs bot processes right now. One row per platform; the holder renews
-- expires_at every supervisor pass and any other instance may take the row once it has
-- passed, which is what makes the second API instance take the bots over by itself.
CREATE TABLE IF NOT EXISTS runtime_leases (
    name        VARCHAR(64) PRIMARY KEY,
    holder      VARCHAR(160) NOT NULL DEFAULT '',
    expires_at  TIMESTAMP NOT NULL,
    updated_at  TIMESTAMP NOT NULL
);
