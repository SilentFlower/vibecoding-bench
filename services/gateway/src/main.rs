use claude_code_gateway::config;
use claude_code_gateway::handler;
use claude_code_gateway::service;
use claude_code_gateway::service::usage_poller::UsagePollerService;
use claude_code_gateway::service::v3_scheduling::V3Scheduler;
use claude_code_gateway::store;
use claude_code_gateway::store::diagnostics_store::DiagnosticsStore;
use claude_code_gateway::store::scheduling_store::SchedulingStore;
use claude_code_gateway::tlsfp;

use std::env;
use std::path::Path;
use std::process::exit;
use std::sync::Arc;
use tracing::{info, warn};

#[cfg(all(target_os = "linux", target_env = "gnu"))]
mod heap_reclaim;

#[tokio::main]
async fn main() {
    let arguments: Vec<String> = env::args().collect();
    if arguments
        .get(1)
        .is_some_and(|value| value == "database-migrations")
    {
        match store::database_migrations::maintenance(&arguments).await {
            Ok(value) => println!("{value}"),
            Err(reason) => {
                eprintln!("{reason}");
                exit(1);
            }
        }
        return;
    }
    service::system_update::validate_startup().expect("部署维护状态无效，请先恢复更新服务");
    let cfg = config::Config::load();

    // 初始化日志
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| cfg.log_level.clone().into()),
        )
        .init();

    // 注册 sqlx Any 驱动
    sqlx::any::install_default_drivers();

    // 初始化数据库：待机槽（Standby）仅只读核验 schema，零 DB 写入，避免预热期与活跃槽争写 SQLite。
    let initial_stage = service::slot_lifecycle::init_from_environment();
    let driver = cfg.database.driver();
    let dsn = cfg.database.dsn();
    info!(
        "database: {} ({}) slot={:?} stage={}",
        driver,
        dsn,
        service::slot_lifecycle::current_slot(),
        initial_stage.as_str()
    );

    let pool = if initial_stage == service::slot_lifecycle::SlotStage::Standby {
        let pool = store::db::init_db(&driver, &dsn)
            .await
            .expect("init standby db failed");
        let plan = store::database_migrations::plan(&pool, None)
            .await
            .expect("verify standby db schema failed");
        if let Err(reason) = store::database_migrations::verify_standby_schema_plan(&plan) {
            panic!("{reason}: {plan}");
        }
        pool
    } else {
        store::db::init_startup_db(&driver, &dsn)
            .await
            .expect("init db failed")
    };

    // 缓存：优先 Redis，回退内存
    let cache: Arc<dyn store::cache::CacheStore> = match &cfg.redis {
        Some(redis_cfg) => {
            match store::redis::RedisStore::new(
                &redis_cfg.host,
                redis_cfg.port,
                &redis_cfg.password,
                redis_cfg.db,
            )
            .await
            {
                Ok(r) => {
                    info!("using redis cache");
                    Arc::new(r)
                }
                Err(e) => {
                    info!("redis unavailable ({}), using in-memory cache", e);
                    Arc::new(store::memory::MemoryStore::new())
                }
            }
        }
        None => {
            info!("no redis configured, using in-memory cache");
            Arc::new(store::memory::MemoryStore::new())
        }
    };

    let account_store = Arc::new(store::account_store::AccountStore::new(
        pool.clone(),
        driver.clone(),
    ));
    let token_store = Arc::new(store::token_store::TokenStore::new(
        pool.clone(),
        driver.clone(),
    ));
    let settings_store = Arc::new(store::settings_store::SettingsStore::new_with_driver(
        pool.clone(),
        driver.clone(),
    ));
    if initial_stage != service::slot_lifecycle::SlotStage::Standby {
        settings_store
            .ensure_scheduling_defaults()
            .await
            .expect("补齐调度默认配置失败");
        settings_store
            .ensure_native_message_cache_defaults()
            .await
            .expect("初始化原生消息缓存默认配置失败");
        settings_store
            .ensure_subagent_cache_ttl()
            .await
            .expect("初始化子代理缓存时长失败");
        settings_store
            .ensure_cli_bg_status_classifier_models_defaults()
            .await
            .expect("初始化后台状态分类模型默认配置失败");
    }
    let prime_log_store = Arc::new(store::prime_log_store::PrimeLogStore::new(pool.clone()));
    let usage_store = Arc::new(store::usage_store::UsageStore::new(pool.clone()));
    let capture_root = if driver == "sqlite" {
        Path::new(&dsn).parent().unwrap_or_else(|| Path::new("."))
    } else {
        Path::new("data")
    };
    let diagnostics_store = Arc::new(DiagnosticsStore::with_rejected_ingress_dir(
        pool.clone(),
        Some(capture_root.join("rejected-request-ingress")),
    ));

    let proxy_client_pool_enabled = settings_store
        .get_value(
            "proxy_client_pool_enabled",
            store::settings_store::DEFAULT_PROXY_CLIENT_POOL_ENABLED,
        )
        .await
        .expect("load proxy client pool setting failed")
        != "false";
    tlsfp::set_request_client_pool_enabled(proxy_client_pool_enabled);
    info!(
        "proxy client pool: {}",
        if proxy_client_pool_enabled {
            "enabled"
        } else {
            "disabled"
        }
    );

    let mut account_service = service::account::AccountService::new(
        account_store.clone(),
        cache.clone(),
        settings_store.clone(),
    );
    let mut v3_scheduler_for_bg: Option<Arc<V3Scheduler>> = None;
    if ["V3_RUNTIME_URL", "V3_DEPLOYMENT_ID"]
        .iter()
        .any(|key| env::var(key).is_ok_and(|value| !value.is_empty()))
    {
        let scheduler = Arc::new(V3Scheduler::new(Arc::new(SchedulingStore::new(
            pool.clone(),
        ))));
        scheduler
            .reload(&settings_store)
            .await
            .expect("加载 v3 调度设置失败");
        v3_scheduler_for_bg = Some(scheduler.clone());
        account_service = account_service.with_scheduler(scheduler);
    }
    let account_svc = Arc::new(account_service);
    // 启动时为全部选号入口加载同一智能配置
    account_svc
        .reload_scheduling_config()
        .await
        .expect("加载智能调度配置失败");
    let rewriter = Arc::new(service::rewriter::Rewriter::new());
    let gateway_svc = Arc::new(
        service::gateway::GatewayService::new(
            account_svc.clone(),
            rewriter.clone(),
            settings_store.clone(),
            usage_store,
        )
        .with_diagnostics(diagnostics_store),
    );
    gateway_svc
        .reload_native_idle_timeout()
        .await
        .expect("原生空闲配置加载失败");
    gateway_svc
        .reload_tui_pressure_reclaim_secs()
        .await
        .expect("V2 压力回收配置加载失败");
    gateway_svc
        .reload_system_role_models()
        .await
        .expect("load system role models failed");
    gateway_svc
        .reload_session_policy_block_config()
        .await
        .expect("会话封禁配置加载失败");
    gateway_svc
        .reload_access_profile_config()
        .await
        .expect("load access/profile config failed");
    gateway_svc
        .reload_cache_control_ttl_rewrite()
        .await
        .expect("load cache control ttl rewrite failed");
    gateway_svc
        .reload_message_cache_control_rewrite()
        .await
        .expect("load message cache control rewrite failed");
    gateway_svc
        .reload_fable_sticky_quota_fallback_enabled()
        .await
        .expect("load fable sticky quota fallback setting failed");
    gateway_svc
        .reload_fable_weekly_usage_limit_percent()
        .await
        .expect("load fable weekly usage limit percent setting failed");
    gateway_svc
        .reload_warmup_intercept_config()
        .await
        .expect("load warmup intercept config failed");
    gateway_svc
        .reload_cli_bg_status_classifier_config()
        .await
        .expect("load cli-bg status classifier config failed");
    gateway_svc
        .reload_disabled_thinking_rewrite()
        .await
        .expect("load disabled thinking rewrite config failed");
    gateway_svc
        .reload_assistant_prefill_intercept_config()
        .await
        .expect("load assistant prefill intercept config failed");
    gateway_svc
        .reload_blocked_client_tools()
        .await
        .expect("load blocked client tools failed");
    if gateway_svc.reload_request_log_mode().await.is_err() {
        warn!("请求日志模式读取失败，沿用当前摘要策略");
    }
    gateway_svc
        .reload_stream_stability_config()
        .await
        .expect("load stream stability config failed");
    let token_tester = Arc::new(service::oauth::TokenTester::new());
    let oauth_flow_svc = Arc::new(service::oauth_flow::OAuthFlowService::new());

    // v3 仅在旧额度周期结束后补充观测；旧实例沿用账号轮询开关。
    let usage_poller = Arc::new(
        if env::var("V3_RUNTIME_URL")
            .unwrap_or_default()
            .trim()
            .is_empty()
        {
            UsagePollerService::new(account_svc.clone(), cfg.usage_poll_interval, true)
        } else {
            UsagePollerService::for_resets(account_svc.clone())
        },
    );

    // 峰值 5h 窗口预热调度器:每天 HH:10 对活跃账号发小型 Haiku 请求,
    // 主动启动 Anthropic 侧的 5h 窗口,使其重置点落在下午用户高峰附近。
    let prime_poller = Arc::new(service::prime_poller::PrimePollerService::new(
        account_svc.clone(),
        settings_store.clone(),
        prime_log_store.clone(),
    ));

    let app = handler::router::build_router(
        &cfg,
        gateway_svc.clone(),
        account_svc.clone(),
        token_tester,
        token_store,
        settings_store,
        prime_log_store,
        oauth_flow_svc,
    );

    let addr = format!("{}:{}", cfg.server.host, cfg.server.port);
    if cfg.server.tls_cert.is_some() {
        info!("claude-code-gateway listening on https://{}", addr);
    } else {
        info!("claude-code-gateway listening on http://{}", addr);
    }

    let listener = tokio::net::TcpListener::bind(&addr).await.unwrap();
    // 仅当进入 Active 阶段后才启动所有后台调度与对账循环，防止蓝绿双活并发调度。
    let bg_scheduler = v3_scheduler_for_bg;
    let bg_account_svc = account_svc.clone();
    let bg_gateway_svc = gateway_svc.clone();
    let bg_usage_poller = usage_poller;
    let bg_prime_poller = prime_poller;
    tokio::spawn(async move {
        service::slot_lifecycle::wait_until_active().await;
        info!("gateway 进入 Active 阶段，启动全部后台调度与对账循环");
        if let Some(scheduler) = bg_scheduler {
            scheduler.start_cleanup();
        }
        if service::runtime_transport::tui_runtime_configured() {
            bg_account_svc.start_agy_reconciliation();
            bg_account_svc.start_tui_backend_reconciliation();
        }
        tokio::spawn({
            let poller = bg_usage_poller.clone();
            async move { poller.run().await }
        });
        tokio::spawn({
            let poller = bg_prime_poller.clone();
            async move { poller.run().await }
        });
        bg_gateway_svc.start_native_prewarm();
        #[cfg(all(target_os = "linux", target_env = "gnu"))]
        if matches!(env::var("V3_ROLE").as_deref(), Ok("gateway")) {
            tokio::spawn(heap_reclaim::run());
        }
    });

    // 优雅处理 SIGTERM/SIGINT：停 accept 并等待在途响应流排空后安全退出。
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            #[cfg(unix)]
            {
                let mut sigterm =
                    tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                        .expect("register SIGTERM");
                tokio::select! {
                    _ = sigterm.recv() => {}
                    _ = tokio::signal::ctrl_c() => {}
                }
            }
            #[cfg(not(unix))]
            {
                let _ = tokio::signal::ctrl_c().await;
            }
            info!("gateway 收到退出信号，开始优雅排空在途请求");
        })
        .await
        .unwrap();
}
